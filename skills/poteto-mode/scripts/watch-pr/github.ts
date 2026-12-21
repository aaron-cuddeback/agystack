import { spawn } from "node:child_process";
import type * as T from "./types.ts";
import { nonEmpty, parsePrNumber } from "./types.ts";
export const REVIEW_THREADS_QUERY =
  "\nquery ReviewThreads($owner: String!, $repo: String!, $pr: Int!, $after: String) {\n  repository(owner: $owner, name: $repo) {\n    pullRequest(number: $pr) {\n      comments(last: 50) {\n        nodes {\n          body\n          createdAt\n          author { login }\n        }\n      }\n      reviewThreads(first: 100, after: $after) {\n        pageInfo {\n          hasNextPage\n          endCursor\n        }\n        nodes {\n          id\n          isResolved\n          comments(first: 10) {\n            nodes {\n              body\n              createdAt\n              path\n              line\n              author { login }\n            }\n          }\n        }\n      }\n    }\n  }\n}\n";
export const PR_COMMIT_STATUS_QUERY =
  "\nquery PrCommitStatuses($owner: String!, $repo: String!, $pr: Int!) {\n  repository(owner: $owner, name: $repo) {\n    pullRequest(number: $pr) {\n      commits(last: 50) {\n        nodes {\n          commit {\n            oid\n            statusCheckRollup {\n              state\n            }\n          }\n        }\n      }\n    }\n  }\n}\n";
export const PR_CHECK_ROLLUP_QUERY =
  "\nquery PrCheckRollup($owner: String!, $repo: String!, $pr: Int!, $after: String) {\n  repository(owner: $owner, name: $repo) {\n    pullRequest(number: $pr) {\n      commits(last: 1) {\n        nodes {\n          commit {\n            statusCheckRollup {\n              contexts(first: 100, after: $after) {\n                pageInfo {\n                  hasNextPage\n                  endCursor\n                }\n                nodes {\n                  __typename\n                  ... on CheckRun {\n                    name\n                    status\n                    conclusion\n                    detailsUrl\n                  }\n                  ... on StatusContext {\n                    context\n                    state\n                    targetUrl\n                  }\n                }\n              }\n            }\n          }\n        }\n      }\n    }\n  }\n}\n";

export interface CommandResult {
  readonly code: number;
  readonly stdout: string;
  readonly stderr: string;
}
export type GhRunner = (
  argv: readonly [string, ...string[]]
) => Promise<CommandResult>;
export class WatcherQueryError extends Error {
  readonly failure: T.QueryFailure;
  readonly hasStderr: boolean;
  constructor(failure: T.QueryFailure, hasStderr = true) {
    super(failure.detail);
    this.name = "WatcherQueryError";
    this.failure = failure;
    this.hasStderr = hasStderr;
  }
}
export class ChecksUnavailable extends WatcherQueryError {
  constructor(detail: string) {
    super({ kind: "checks-unavailable", retryable: true, detail });
    this.name = "ChecksUnavailable";
  }
}
const firstLine = (value: string): string =>
  value.trim().split(/\r?\n/, 1)[0]?.slice(0, 240) ?? "";
const commandLabel = (argv: readonly [string, ...string[]]): string =>
  argv.map((arg) => (arg.startsWith("query=") ? "query=..." : arg)).join(" ");
function run(argv: readonly [string, ...string[]]): Promise<CommandResult> {
  return new Promise((resolve, reject) => {
    const child = spawn(argv[0], argv.slice(1), {
      stdio: ["ignore", "pipe", "pipe"],
    });
    let stdout = "";
    let stderr = "";
    child.stdout.setEncoding("utf8");
    child.stderr.setEncoding("utf8");
    child.stdout.on("data", (chunk: string) => {
      stdout += chunk;
    });
    child.stderr.on("data", (chunk: string) => {
      stderr += chunk;
    });
    child.on("error", reject);
    child.on("close", (code) => resolve({ code: code ?? -1, stdout, stderr }));
  });
}
function parseJson(text: string, label: string): unknown {
  try {
    return JSON.parse(text);
  } catch (error) {
    throw new WatcherQueryError({
      kind: "json-parse",
      retryable: true,
      detail: `${label}: ${error instanceof Error ? error.message : String(error)}`,
    });
  }
}
async function runJson(
  argv: readonly [string, ...string[]],
  runner: GhRunner = run
): Promise<unknown> {
  const result = await runner(argv);
  if (result.code !== 0) {
    const stderrLine = firstLine(result.stderr);
    throw new WatcherQueryError(
      {
        kind: "command-exit",
        retryable: true,
        code: result.code,
        detail: stderrLine || `${commandLabel(argv)} exited ${result.code}`,
      },
      stderrLine.length > 0
    );
  }
  return parseJson(result.stdout, commandLabel(argv));
}
function raw(value: unknown): string {
  try {
    return JSON.stringify(value);
  } catch {
    return String(value);
  }
}
function missing(path: string, value?: unknown): never {
  throw new WatcherQueryError({
    kind: "missing-key",
    retryable: true,
    detail:
      value === undefined
        ? `missing ${path}`
        : `invalid ${path}: ${raw(value)}`,
    ...(value === undefined ? {} : { rawValue: raw(value) }),
  });
}
function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}
function record(value: unknown, path: string): Record<string, unknown> {
  if (!isRecord(value)) missing(path, value);
  return value;
}
function list(value: unknown, path: string): readonly unknown[] {
  if (!Array.isArray(value)) missing(path, value);
  return value;
}
function at(value: unknown, path: readonly string[]): unknown {
  let current = value;
  for (const key of path) {
    const object = record(current, path.join("."));
    if (!(key in object)) missing(path.join("."));
    current = object[key];
  }
  return current;
}
function string(value: unknown, path: string): string {
  if (typeof value !== "string") missing(path, value);
  return value;
}
const optionalString = (value: unknown, path: string): string | null =>
  value === null ? null : string(value, path);
function enumValue<const V extends readonly string[]>(
  value: unknown,
  values: V,
  path: string
): V[number] {
  if (typeof value === "string")
    for (const candidate of values) if (candidate === value) return candidate;
  return missing(path, value);
}
const nullableEnum = <const V extends readonly string[]>(
  value: unknown,
  values: V,
  path: string
): V[number] | null => (value === null ? null : enumValue(value, values, path));
const MERGE_STATES = [
  "BEHIND",
  "BLOCKED",
  "CLEAN",
  "CONFLICTING",
  "DIRTY",
  "DRAFT",
  "HAS_HOOKS",
  "UNKNOWN",
  "UNSTABLE",
] as const satisfies readonly T.MergeStateStatus[];
const ROLLUP_STATES = [
  "ERROR",
  "EXPECTED",
  "FAILURE",
  "PENDING",
  "SUCCESS",
] as const;
const REVIEW_DECISIONS = [
  "APPROVED",
  "CHANGES_REQUESTED",
  "REVIEW_REQUIRED",
] as const;
// `gh pr view` reports no review decision as "", not null. Only this field does
// it, so the normalization stays here rather than in nullableEnum, where it
// would stop a genuinely unexpected rollup state from failing closed.
const reviewDecision = (value: unknown): T.ReviewDecision =>
  nullableEnum(
    value === "" ? null : value,
    REVIEW_DECISIONS,
    "pull request.reviewDecision"
  );
function parseRemote(value: string): T.Repository | null {
  let normalized = value.trim();
  if (normalized.startsWith("git@github.com:"))
    normalized = `https://github.com/${normalized.slice(15)}`;
  if (normalized.startsWith("ssh://git@github.com/"))
    normalized = `https://github.com/${normalized.slice(21)}`;
  try {
    const url = new URL(normalized);
    const parts = url.pathname
      .replace(/\.git$/, "")
      .split("/")
      .filter(Boolean);
    if (
      url.protocol !== "https:" ||
      url.hostname !== "github.com" ||
      url.port ||
      url.username ||
      url.password ||
      url.search ||
      url.hash ||
      parts.length !== 2
    )
      return null;
    return { owner: parts[0], repo: parts[1] };
  } catch {
    return null;
  }
}
function parsePrUrl(value: string): T.PrContext {
  try {
    const url = new URL(value);
    const parts = url.pathname.split("/").filter(Boolean);
    if (
      url.protocol !== "https:" ||
      url.hostname !== "github.com" ||
      url.port ||
      url.username ||
      url.password ||
      url.search ||
      url.hash ||
      parts.length !== 4 ||
      parts[2] !== "pull"
    )
      throw new Error("not a canonical GitHub pull URL");
    return {
      owner: parts[0],
      repo: parts[1],
      number: parsePrNumber(Number(parts[3])),
    };
  } catch (error) {
    throw new WatcherQueryError({
      kind: "invalid-context-url",
      retryable: false,
      rawValue: value,
      detail: `could not infer owner/repo from PR URL: ${value} (${error instanceof Error ? error.message : String(error)})`,
    });
  }
}
function checkDetails(value: Record<string, unknown>, nameKey: string) {
  return {
    name: string(value[nameKey], nameKey),
    description: typeof value.description === "string" ? value.description : "",
    link:
      typeof value.link === "string"
        ? value.link
        : typeof value.detailsUrl === "string"
          ? value.detailsUrl
          : "",
    workflow: typeof value.workflow === "string" ? value.workflow : "",
  };
}
export function parseFastCheck(value: unknown): T.Check {
  const object = record(value, "check");
  const details = checkDetails(object, "name");
  const state = string(object.state, "check.state").toUpperCase();
  const bucket = string(object.bucket, "check.bucket");
  if (state === "ACTION_REQUIRED") return gateOr("failed", details, state);
  if (bucket === "fail" || ["FAILURE", "ERROR"].includes(state))
    return { ...details, kind: "failed", reportedState: state };
  if (bucket === "pending") return gateOr("pending", details, state);
  if (bucket === "pass")
    return { ...details, kind: "passed", reportedState: state };
  if (bucket === "skipping")
    return { ...details, kind: "skipped", reportedState: state };
  return { ...details, kind: "failed", reportedState: state };
}
const OWNER_APPROVAL_GATE_CHECK = "Code Review Gate";

function gateOr(
  kind: "pending" | "failed",
  details: {
    readonly name: string;
    readonly description: string;
    readonly link: string;
    readonly workflow: string;
  },
  reportedState: string
): T.Check {
  return details.name === OWNER_APPROVAL_GATE_CHECK
    ? {
        ...details,
        kind: "code-review-gate",
        name: OWNER_APPROVAL_GATE_CHECK,
        reportedState,
      }
    : { ...details, kind, reportedState };
}
type CheckDetailsFields = {
  readonly name: string;
  readonly description: string;
  readonly link: string;
  readonly workflow: string;
};
function mapCheckRunState(
  statusValue: unknown,
  conclusionValue: unknown,
  details: CheckDetailsFields
): T.Check {
  const status =
    typeof statusValue === "string" ? statusValue.toUpperCase() : "";
  const conclusion =
    typeof conclusionValue === "string" ? conclusionValue.toUpperCase() : "";
  if (status !== "COMPLETED") return gateOr("pending", details, "PENDING");
  if (conclusion === "SUCCESS")
    return { ...details, kind: "passed", reportedState: "SUCCESS" };
  if (conclusion === "NEUTRAL" || conclusion === "SKIPPED")
    return { ...details, kind: "skipped", reportedState: conclusion };
  if (conclusion === "ACTION_REQUIRED")
    return gateOr("failed", details, conclusion);
  return { ...details, kind: "failed", reportedState: "FAILURE" };
}
function mapStatusState(
  stateValue: unknown,
  details: CheckDetailsFields
): T.Check {
  const state = typeof stateValue === "string" ? stateValue.toUpperCase() : "";
  if (state === "PENDING" || state === "EXPECTED")
    return gateOr("pending", details, "PENDING");
  return state === "SUCCESS"
    ? { ...details, kind: "passed", reportedState: state }
    : { ...details, kind: "failed", reportedState: state || "FAILURE" };
}
export function mapRollupNode(value: unknown): T.Check | null {
  const object = record(value, "rollup node");
  const typename = object.__typename;
  if (typename !== "CheckRun" && typename !== "StatusContext") return null;
  const details = checkDetails(
    object,
    typename === "CheckRun" ? "name" : "context"
  );
  const link =
    typeof object.targetUrl === "string" ? object.targetUrl : details.link;
  return typename === "CheckRun"
    ? mapCheckRunState(object.status, object.conclusion, { ...details, link })
    : mapStatusState(object.state, { ...details, link });
}
function parseComment(value: unknown): T.ReviewComment {
  const object = record(value, "review comment");
  const author =
    object.author === null
      ? null
      : record(object.author, "review comment.author");
  return {
    authorLogin:
      author === null
        ? null
        : optionalString(author.login, "review comment.author.login"),
    body: string(object.body, "review comment.body"),
    path: optionalString(object.path, "review comment.path"),
    line:
      object.line === null
        ? null
        : Number.isInteger(object.line)
          ? Number(object.line)
          : missing("review comment.line", object.line),
    createdAt: string(object.createdAt, "review comment.createdAt"),
  };
}
function isBugbot(comment: T.ReviewComment | null): boolean {
  if (comment === null) return false;
  const author = (comment.authorLogin ?? "").toLowerCase();
  const body = comment.body.toLowerCase();
  return (
    author.includes("bugbot") ||
    ((author === "cursor" || author === "cursor[bot]") &&
      [
        "bugbot",
        "cursor_automation_id",
        "run_id:",
        "agentic security review",
        "description start",
        "severity",
      ].some((token) => body.includes(token)))
  );
}
function passKey(comment: T.ReviewComment | null): string | null {
  if (comment === null) return null;
  for (const pattern of [
    /RUN_ID:\s*([a-zA-Z0-9_.:-]+)/,
    /CURSOR_AUTOMATION_ID:\s*([a-zA-Z0-9_.:-]+)/,
  ]) {
    const match = pattern.exec(comment.body);
    if (match?.[1]) return match[1];
  }
  return null;
}
export function parseReviewThreadPage(value: unknown): T.ReviewThreadPage {
  const reviewThreads = record(
    at(value, ["data", "repository", "pullRequest", "reviewThreads"]),
    "reviewThreads"
  );
  const nodes = list(reviewThreads.nodes, "reviewThreads.nodes");
  const threads: T.RawReviewThread[] = [];
  for (const node of nodes) {
    const thread = record(node, "review thread");
    if (typeof thread.isResolved !== "boolean")
      missing("review thread.isResolved", thread.isResolved);
    const comments = list(
      at(thread, ["comments", "nodes"]),
      "review thread.comments.nodes"
    );
    threads.push({
      id: string(thread.id, "review thread.id"),
      firstComment: comments.length === 0 ? null : parseComment(comments[0]),
      resolved: thread.isResolved,
    });
  }
  const page = record(reviewThreads.pageInfo, "reviewThreads.pageInfo");
  if (typeof page.hasNextPage !== "boolean")
    missing("reviewThreads.pageInfo.hasNextPage", page.hasNextPage);
  const cursor = optionalString(
    page.endCursor,
    "reviewThreads.pageInfo.endCursor"
  );
  return { threads, endCursor: page.hasNextPage && cursor ? cursor : null };
}
export function buildReviewThreads(
  threads: readonly T.RawReviewThread[]
): readonly T.ReviewThread[] {
  const keys = new Set<string>();
  let keyless = false;
  for (const thread of threads) {
    if (!isBugbot(thread.firstComment)) continue;
    const key = passKey(thread.firstComment);
    if (key === null) keyless = true;
    else keys.add(key);
  }
  const passes = keys.size > 0 ? keys.size : keyless ? 1 : 0;
  return threads
    .filter((thread) => !thread.resolved)
    .map(({ id, firstComment }) => ({
      id,
      firstComment,
      isBugbot: isBugbot(firstComment),
      bugbotReviewPasses: passes,
    }));
}
export function parsePullRequest(
  value: unknown,
  context: T.PrContext
): T.PullRequestFacts {
  const object = record(value, "pull request");
  if (typeof object.isDraft !== "boolean")
    missing("pull request.isDraft", object.isDraft);
  return {
    context,
    mergeable: enumValue(
      object.mergeable,
      ["MERGEABLE", "CONFLICTING", "UNKNOWN"] as const,
      "pull request.mergeable"
    ),
    mergeStateStatus: enumValue(
      object.mergeStateStatus,
      MERGE_STATES,
      "pull request.mergeStateStatus"
    ),
    reviewDecision: reviewDecision(object.reviewDecision),
    headRefOid: optionalString(object.headRefOid, "pull request.headRefOid"),
    headRefName: string(object.headRefName, "pull request.headRefName"),
    baseRefName: string(object.baseRefName, "pull request.baseRefName"),
    state: enumValue(
      object.state,
      ["OPEN", "CLOSED", "MERGED"] as const,
      "pull request.state"
    ),
    mergedAt: optionalString(object.mergedAt, "pull request.mergedAt"),
    isDraft: object.isDraft,
  };
}
function graphqlArgs(
  query: string,
  context: T.PrContext
): [string, ...string[]] {
  return [
    "gh",
    "api",
    "graphql",
    "-f",
    `query=${query}`,
    "-f",
    `owner=${context.owner}`,
    "-f",
    `repo=${context.repo}`,
    "-F",
    `pr=${context.number}`,
  ];
}

const MAX_REST_PAGES = 100;
const RATE_LIMIT_RE = /\brate\s*limit/i;
const GRAPHQL_REJECTION_RE =
  /resource not accessible|forbidden|\b403\b|\b401\b|unauthorized|insufficient|scope|permission|blocked|denied|statuscheckrollup|reviewthreads|cannot query field|does(?:n't| not) exist|\b(?:field|type)\b[^\n;]*\bnot[\s_]found\b|\bnot[\s_]found\b[^\n;]*\bfield\b/i;
const REST_PERMISSION_DENIAL_RE =
  /resource not accessible|forbidden|\b403\b|\b401\b|unauthorized|insufficient|scope|permission|denied/i;
const ZERO_ISSUE_COUNT = "(?:no|zero|0)";
const POSITIVE_ISSUE_COUNT = "[1-9]\\d*";
const BOT_ISSUE_NOUN =
  "(?:potential\\s+|new\\s+|security\\s+|actionable\\s+)?(?:bugs?|issues?|findings?|vulnerabilities|threads?)";
const CLEAN_BOT_SUMMARY_RE = new RegExp(
  `\\b(?:${ZERO_ISSUE_COUNT}\\s+${BOT_ISSUE_NOUN}\\s+found|(?:found|reported)\\s+${ZERO_ISSUE_COUNT}\\s+${BOT_ISSUE_NOUN}|did(?:n't|\\s+not)\\s+find\\s+any\\s+${BOT_ISSUE_NOUN})\\b`,
  "i"
);
const POSITIVE_BUGBOT_FINDING_COUNT_RE = new RegExp(
  `\\b(?:(?:found|reported)\\s+${POSITIVE_ISSUE_COUNT}\\s+${BOT_ISSUE_NOUN}|${POSITIVE_ISSUE_COUNT}\\s+${BOT_ISSUE_NOUN}\\s+found|left\\s+${POSITIVE_ISSUE_COUNT}\\s+(?:inline\\s+)?comments?)\\b`,
  "i"
);
const INFORMATIONAL_BOT_SUMMARY_RE = /<!--\s*CURSOR_SUMMARY\s*-->/i;
const STRICT_BUGBOT_FINDING_MARKER_RE =
  /RUN_ID:|CURSOR_AUTOMATION_ID:|BUGBOT_BUG_ID:|<!--\s*DESCRIPTION START\s*-->/i;
const BUGBOT_FINDING_MARKER_RE =
  /RUN_ID:|CURSOR_AUTOMATION_ID:|BUGBOT_BUG_ID:|<!--\s*DESCRIPTION START\s*-->|\bseverity\b|agentic security review/i;
const BUGBOT_HEADER_LINE_RE =
  /^(?:stale\s+bugbot\s+comment\s+from\s+a\s+previous\s+run\.?|cursor\s+bugbot\s+(?:has\s+)?reviewed\s+(?:your\s+changes|this\s+(?:commit|pr|pull\s+request))(?:\s+for\s+commit\s+[0-9a-f]{7,40})?(?:\s+(?:using|with)\s+(?:[a-z0-9_-]+\s+){1,3}effort)?(?:\s+and\s+(?:found\s+\d+\s+(?:potential\s+|new\s+|security\s+|actionable\s+)?(?:bugs?|issues?|findings?|vulnerabilities)|left\s+\d+\s+(?:inline\s+)?comments?))?\.?)$/i;

function hasGraphqlErrors(
  value: unknown
): value is { readonly errors: readonly [unknown, ...unknown[]] } {
  return isRecord(value) && Array.isArray(value.errors) && value.errors.length > 0;
}
function formatGraphqlErrorItem(item: unknown): string {
  if (!isRecord(item)) return raw(item);
  const parts: string[] = [];
  if (typeof item.type === "string" && item.type) parts.push(item.type);
  if (typeof item.message === "string" && item.message) parts.push(item.message);
  if (Array.isArray(item.path) && item.path.length > 0)
    parts.push(item.path.map(String).join("."));
  return parts.length > 0 ? parts.join(": ") : raw(item);
}
function graphqlError(
  errors: readonly [unknown, ...unknown[]]
): WatcherQueryError {
  return new WatcherQueryError({
    kind: "command-exit",
    retryable: true,
    code: 1,
    detail: errors.map(formatGraphqlErrorItem).join("; "),
  });
}
function isGraphqlRejection(
  error: unknown,
  scope: "rollup" | "threads"
): boolean {
  if (!(error instanceof WatcherQueryError)) return false;
  if (error.failure.kind === "command-exit")
    return (
      error.hasStderr &&
      !RATE_LIMIT_RE.test(error.failure.detail) &&
      GRAPHQL_REJECTION_RE.test(error.failure.detail)
    );
  if (error.failure.kind === "missing-key") {
    if (scope === "rollup") return true;
    return !/reviewThreads\.pageInfo|review thread\.|review comment\./.test(
      error.failure.detail
    );
  }
  return false;
}
function isRestPermissionDenial(error: unknown): boolean {
  return (
    error instanceof WatcherQueryError &&
    error.failure.kind === "command-exit" &&
    error.hasStderr &&
    !RATE_LIMIT_RE.test(error.failure.detail) &&
    REST_PERMISSION_DENIAL_RE.test(error.failure.detail)
  );
}
function extractBugbotBugIds(body: string): readonly string[] {
  const ids: string[] = [];
  for (const match of body.matchAll(/BUGBOT_BUG_ID:\s*([a-zA-Z0-9_.:-]+)/gi))
    if (match[1]) ids.push(match[1]);
  return ids;
}
function prCacheKey(context: T.PrContext): string {
  return `${context.owner}/${context.repo}#${context.number}`;
}
function extractActionsRunId(url: string): string | null {
  const match = /\/actions\/runs\/(\d+)(?=[/?#]|$)/.exec(url);
  return match?.[1] ?? null;
}
function nullableOptionalString(value: unknown, path: string): string | null {
  return value === null || value === undefined ? null : string(value, path);
}
function nullableOptionalInt(value: unknown, path: string): number | null {
  if (value === null || value === undefined) return null;
  if (typeof value === "number" && Number.isInteger(value)) return value;
  return missing(path, value);
}
function parseRestAuthorLogin(value: unknown, path: string): string | null {
  if (value === null || value === undefined) return null;
  const user = record(value, path);
  return nullableOptionalString(user.login, `${path}.login`);
}
function mapRestCheckRun(object: Record<string, unknown>, index: number): T.Check {
  const app = isRecord(object.app) ? object.app : null;
  const workflow =
    app && typeof app.name === "string" && app.name
      ? app.name
      : app && typeof app.slug === "string"
        ? app.slug
        : "";
  const link =
    typeof object.details_url === "string" && object.details_url
      ? object.details_url
      : typeof object.html_url === "string"
        ? object.html_url
        : "";
  const description =
    isRecord(object.output) && typeof object.output.title === "string"
      ? object.output.title
      : "";
  return mapCheckRunState(object.status, object.conclusion, {
    name: string(object.name, `check_runs[${index}].name`),
    description,
    link,
    workflow,
  });
}
function mapRestActionsJob(
  value: unknown,
  index: number,
  run: ParsedWorkflowRun
): T.Check {
  const object = record(value, `jobs[${index}]`);
  const workflow =
    typeof object.workflow_name === "string" && object.workflow_name
      ? object.workflow_name
      : run.name;
  const link =
    typeof object.html_url === "string" && object.html_url
      ? object.html_url
      : run.htmlUrl;
  return mapCheckRunState(object.status, object.conclusion, {
    name: string(object.name, `jobs[${index}].name`),
    description: "",
    link,
    workflow,
  });
}
interface ParsedWorkflowRun {
  readonly key: string;
  readonly id: number | null;
  readonly runNumber: number;
  readonly runAttempt: number;
  readonly name: string;
  readonly htmlUrl: string;
  readonly checkSuiteId: number | null;
  readonly status: unknown;
  readonly conclusion: unknown;
  readonly index: number;
}
function parseWorkflowRun(value: unknown, index: number): ParsedWorkflowRun {
  const object = record(value, `workflow_runs[${index}]`);
  const name = string(object.name, `workflow_runs[${index}].name`);
  const workflowId = nullableOptionalInt(
    object.workflow_id,
    `workflow_runs[${index}].workflow_id`
  );
  const path = nullableOptionalString(
    object.path,
    `workflow_runs[${index}].path`
  );
  const key =
    workflowId !== null
      ? `id:${workflowId}`
      : path !== null && path.length > 0
        ? `path:${path}`
        : `name:${name.trim().toLowerCase()}`;
  return {
    key,
    id: nullableOptionalInt(object.id, `workflow_runs[${index}].id`),
    runNumber:
      nullableOptionalInt(
        object.run_number,
        `workflow_runs[${index}].run_number`
      ) ?? 0,
    runAttempt:
      nullableOptionalInt(
        object.run_attempt,
        `workflow_runs[${index}].run_attempt`
      ) ?? 0,
    name,
    htmlUrl: typeof object.html_url === "string" ? object.html_url : "",
    checkSuiteId: nullableOptionalInt(
      object.check_suite_id,
      `workflow_runs[${index}].check_suite_id`
    ),
    status: object.status,
    conclusion: object.conclusion,
    index,
  };
}
function isNewerWorkflowRun(
  candidate: ParsedWorkflowRun,
  current: ParsedWorkflowRun
): boolean {
  if (candidate.runNumber !== current.runNumber)
    return candidate.runNumber > current.runNumber;
  if (candidate.runAttempt !== current.runAttempt)
    return candidate.runAttempt > current.runAttempt;
  const candidateId = candidate.id ?? 0;
  const currentId = current.id ?? 0;
  if (candidateId !== currentId) return candidateId > currentId;
  return candidate.index > current.index;
}
interface CheckRunCoverage {
  readonly suiteIds: ReadonlySet<number>;
  readonly actionRunIds: ReadonlySet<string>;
  readonly pendingSuiteIds: ReadonlySet<number>;
  readonly pendingActionRunIds: ReadonlySet<string>;
}
function isCompletedStatus(status: unknown): boolean {
  return typeof status === "string" && status.trim().toLowerCase() === "completed";
}
function isWorkflowRunCovered(
  run: ParsedWorkflowRun,
  coverage: CheckRunCoverage
): boolean {
  if (!isCompletedStatus(run.status)) {
    if (
      run.checkSuiteId !== null &&
      coverage.pendingSuiteIds.has(run.checkSuiteId)
    )
      return true;
    if (run.id !== null && coverage.pendingActionRunIds.has(String(run.id)))
      return true;
    return false;
  }
  if (run.checkSuiteId !== null && coverage.suiteIds.has(run.checkSuiteId))
    return true;
  if (run.id !== null && coverage.actionRunIds.has(String(run.id)))
    return true;
  return false;
}
function mapRestCommitStatus(value: unknown, index: number): T.Check {
  const object = record(value, `statuses[${index}]`);
  return mapStatusState(object.state, {
    name: string(object.context, `statuses[${index}].context`),
    description:
      typeof object.description === "string" ? object.description : "",
    link: typeof object.target_url === "string" ? object.target_url : "",
    workflow: "",
  });
}
type NonNullRollupState = Exclude<T.RollupState, null>;
const ROLLUP_PRECEDENCE: Record<NonNullRollupState, number> = {
  SUCCESS: 1,
  EXPECTED: 2,
  PENDING: 3,
  ERROR: 4,
  FAILURE: 5,
};
function parseRestCombinedStatusState(
  value: unknown,
  path: string
): NonNullRollupState | null {
  if (value === null || value === undefined) return null;
  if (typeof value !== "string") return missing(path, value);
  return enumValue(value.toUpperCase(), ROLLUP_STATES, path);
}
function mergeCombinedStatusState(
  current: NonNullRollupState | null,
  next: NonNullRollupState | null
): NonNullRollupState | null {
  if (next === null) return current;
  if (current === null) return next;
  return ROLLUP_PRECEDENCE[next] > ROLLUP_PRECEDENCE[current] ? next : current;
}
function aggregateRollupState(
  checks: readonly T.Check[],
  combinedStatusState: T.RollupState = null,
  hasCommitStatuses = false
): T.RollupState {
  const failed = checks.filter(
    (check): check is T.FailedCheck => check.kind === "failed"
  );
  if (failed.length > 0) {
    if (failed.some((check) => check.reportedState === "FAILURE"))
      return "FAILURE";
    if (failed.some((check) => check.reportedState === "ERROR"))
      return "ERROR";
    return "FAILURE";
  }
  if (combinedStatusState === "FAILURE" || combinedStatusState === "ERROR")
    return combinedStatusState;
  if (
    checks.some(
      (check) =>
        check.kind === "pending" ||
        (check.kind === "code-review-gate" && check.reportedState === "PENDING")
    ) ||
    (hasCommitStatuses &&
      (combinedStatusState === "PENDING" || combinedStatusState === "EXPECTED"))
  )
    return "PENDING";
  if (checks.length > 0) return "SUCCESS";
  return hasCommitStatuses || combinedStatusState === "SUCCESS"
    ? combinedStatusState
    : null;
}

function stripBugbotReviewBoilerplate(body: string): string {
  return body
    .replace(
      /<!--\s*BUGBOT_FIX_ALL\s*-->[\s\S]*?<!--\s*\/BUGBOT_FIX_ALL\s*-->/gi,
      ""
    )
    .replace(
      /<!--\s*BUGBOT_AUTOFIX_REVIEW_FOOTNOTE_BEGIN\s*-->[\s\S]*?<!--\s*\/BUGBOT_AUTOFIX_REVIEW_FOOTNOTE_END\s*-->/gi,
      ""
    )
    .replace(
      /<sup>\s*(?:Reviewed\s+by|Bugbot\s+Autofix)\b[\s\S]*?<\/sup>/gi,
      ""
    )
    .replace(/<!--\s*\/?BUGBOT_[A-Z0-9_]+\s*-->/gi, "");
}

function isBugbotSummaryHeaderOnly(body: string): boolean {
  const lines = stripBugbotReviewBoilerplate(body)
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line.length > 0);
  return (
    lines.length > 0 && lines.every((line) => BUGBOT_HEADER_LINE_RE.test(line))
  );
}

function isNonBlockingBugbotSummary(
  body: string,
  coveredByInline: boolean
): boolean {
  if (STRICT_BUGBOT_FINDING_MARKER_RE.test(body)) return false;
  if (INFORMATIONAL_BOT_SUMMARY_RE.test(body)) return true;
  if (BUGBOT_FINDING_MARKER_RE.test(body)) return false;
  if (POSITIVE_BUGBOT_FINDING_COUNT_RE.test(body))
    return coveredByInline && isBugbotSummaryHeaderOnly(body);
  if (CLEAN_BOT_SUMMARY_RE.test(body)) return true;
  return coveredByInline && isBugbotSummaryHeaderOnly(body);
}

function extractReviewedCommitSha(body: string): string | null {
  const match = /\bfor\s+commit\s+([0-9a-f]{7,40})\b/i.exec(body);
  return match?.[1]?.toLowerCase() ?? null;
}

function hasMatchingCommitId(
  commitIds: ReadonlySet<string>,
  candidate: string
): boolean {
  for (const commitId of commitIds) {
    const normalized = commitId.toLowerCase();
    if (normalized === candidate) return true;
    if (
      normalized.length >= 7 &&
      candidate.length >= 7 &&
      (normalized.startsWith(candidate) || candidate.startsWith(normalized))
    )
      return true;
  }
  return false;
}

interface RestInlineComment {
  readonly id: number;
  readonly pullRequestReviewId: number | null;
  readonly commitId: string | null;
  readonly originalCommitId: string | null;
  readonly comment: T.ReviewComment;
}
interface RestDecisiveReview {
  readonly id: number;
  readonly state: "APPROVED" | "CHANGES_REQUESTED" | "DISMISSED";
  readonly body: string;
  readonly submittedAt: string;
  readonly comment: T.ReviewComment;
}
interface RestRollupSnapshot {
  readonly checks: readonly T.Check[];
  readonly combinedStatusState: T.RollupState;
  readonly hasCommitStatuses: boolean;
}

type ShaConsumer = "checks" | "threads" | "rollups";

interface CachedHeadSha {
  readonly sha: string;
  readonly usedBy: Set<ShaConsumer>;
}

const DEGRADED_BOT_BANNER_RE =
  /(?:couldn['’]t run|usage limit reached|rate limit exceeded|review skipped)/i;

const KNOWN_REVIEW_BOT_LOGINS = new Set([
  "cursor",
  "bugbot",
  "copilot",
  "coderabbit",
]);

function isKnownReviewBotLogin(login: string | null): boolean {
  if (!login) return false;
  const lower = login.toLowerCase();
  if (KNOWN_REVIEW_BOT_LOGINS.has(lower)) return true;
  if (!lower.endsWith("[bot]")) return false;
  return (
    lower.includes("bugbot") ||
    lower.includes("cursor") ||
    lower.includes("copilot") ||
    lower.includes("coderabbit")
  );
}

function detectDegradedBotBanner(
  authorLogin: string | null,
  body: string
): string | null {
  if (!isKnownReviewBotLogin(authorLogin)) return null;
  const match = DEGRADED_BOT_BANNER_RE.exec(body);
  if (!match) return null;
  const snippet = body.replace(/\s+/g, " ").trim().slice(0, 120);
  return `${authorLogin ?? "bot"}: ${snippet}`;
}

export class GhGitHubReader implements T.GitHubReader {
  private readonly runner: GhRunner;
  private readonly headShaCache = new Map<string, CachedHeadSha>();
  private readonly unobservableExternalCheckPrs = new Set<T.PrNumber>();
  private readonly degradedExternalReviews = new Map<T.PrNumber, string[]>();

  constructor(runner: GhRunner = run) {
    this.runner = runner;
  }

  hasUnobservableExternalChecks(pr: T.PrNumber): boolean {
    return this.unobservableExternalCheckPrs.has(pr);
  }

  anyUnobservableExternalChecks(): boolean {
    return this.unobservableExternalCheckPrs.size > 0;
  }

  getDegradedExternalReviews(pr: T.PrNumber): readonly string[] {
    return this.degradedExternalReviews.get(pr) ?? [];
  }

  anyDegradedExternalReviews(): boolean {
    return this.degradedExternalReviews.size > 0;
  }

  getAllDegradedExternalReviewReasons(): readonly string[] {
    const out: string[] = [];
    for (const reasons of this.degradedExternalReviews.values()) {
      for (const reason of reasons) out.push(reason);
    }
    return out;
  }

  private recordDegradedReviewReasons(
    pr: T.PrNumber,
    reasons: readonly string[]
  ): void {
    if (reasons.length === 0) {
      this.degradedExternalReviews.delete(pr);
    } else {
      this.degradedExternalReviews.set(pr, [...new Set(reasons)]);
    }
  }

  private runJson(argv: readonly [string, ...string[]]): Promise<unknown> {
    return runJson(argv, this.runner);
  }

  private async resolveHeadSha(
    context: T.PrContext,
    consumer: ShaConsumer
  ): Promise<string> {
    const key = prCacheKey(context);
    const cached = this.headShaCache.get(key);
    if (cached !== undefined) {
      if (!cached.usedBy.has(consumer)) {
        cached.usedBy.add(consumer);
        return cached.sha;
      }
      this.headShaCache.delete(key);
    }
    const pr = await this.runJson([
      "gh",
      "api",
      `repos/${context.owner}/${context.repo}/pulls/${context.number}`,
    ]);
    return string(at(pr, ["head", "sha"]), "pull.head.sha");
  }

  private async restListWrapped(
    basePath: string,
    key: string
  ): Promise<readonly unknown[]> {
    const items: unknown[] = [];
    for (let page = 1; page <= MAX_REST_PAGES; page += 1) {
      const separator = basePath.includes("?") ? "&" : "?";
      const url = `${basePath}${separator}per_page=100&page=${page}`;
      const pageItems = list(
        at(await this.runJson(["gh", "api", url]), [key]),
        key
      );
      items.push(...pageItems);
      if (pageItems.length < 100) break;
    }
    return items;
  }

  private async restRollupSnapshot(
    context: T.PrContext,
    resolvedSha?: string
  ): Promise<RestRollupSnapshot> {
    const sha = resolvedSha ?? (await this.resolveHeadSha(context, "checks"));
    let rawCheckRuns: readonly unknown[] = [];
    let checkRunsDenied = false;
    try {
      rawCheckRuns = await this.restListWrapped(
        `repos/${context.owner}/${context.repo}/commits/${sha}/check-runs`,
        "check_runs"
      );
    } catch (error) {
      if (!isRestPermissionDenial(error)) throw error;
      checkRunsDenied = true;
    }
    if (checkRunsDenied) {
      this.unobservableExternalCheckPrs.add(context.number);
    } else {
      this.unobservableExternalCheckPrs.delete(context.number);
    }

    let rawWorkflowRuns: readonly unknown[] = [];
    try {
      rawWorkflowRuns = await this.restListWrapped(
        `repos/${context.owner}/${context.repo}/actions/runs?head_sha=${sha}`,
        "workflow_runs"
      );
    } catch (error) {
      if (!isRestPermissionDenial(error)) throw error;
    }
    const seenCheckRunIds = new Set<number>();
    const suiteIds = new Set<number>();
    const actionRunIds = new Set<string>();
    const pendingSuiteIds = new Set<number>();
    const pendingActionRunIds = new Set<string>();
    const checks: T.Check[] = [];
    for (let index = 0; index < rawCheckRuns.length; index += 1) {
      const object = record(rawCheckRuns[index], `check_runs[${index}]`);
      const id = nullableOptionalInt(object.id, `check_runs[${index}].id`);
      if (id !== null) {
        if (seenCheckRunIds.has(id)) continue;
        seenCheckRunIds.add(id);
      }
      const checkPending = !isCompletedStatus(object.status);
      if (
        isRecord(object.check_suite) &&
        typeof object.check_suite.id === "number" &&
        Number.isInteger(object.check_suite.id)
      ) {
        suiteIds.add(object.check_suite.id);
        if (checkPending) pendingSuiteIds.add(object.check_suite.id);
      }
      for (const field of [object.details_url, object.html_url]) {
        if (typeof field !== "string" || !field) continue;
        const runId = extractActionsRunId(field);
        if (runId !== null) {
          actionRunIds.add(runId);
          if (checkPending) pendingActionRunIds.add(runId);
        }
      }
      checks.push(mapRestCheckRun(object, index));
    }
    const latestWorkflowRuns = new Map<string, ParsedWorkflowRun>();
    for (let index = 0; index < rawWorkflowRuns.length; index += 1) {
      const parsed = parseWorkflowRun(rawWorkflowRuns[index], index);
      const current = latestWorkflowRuns.get(parsed.key);
      if (current === undefined || isNewerWorkflowRun(parsed, current))
        latestWorkflowRuns.set(parsed.key, parsed);
    }
    const coverage: CheckRunCoverage = {
      suiteIds,
      actionRunIds,
      pendingSuiteIds,
      pendingActionRunIds,
    };
    for (const run of latestWorkflowRuns.values()) {
      if (isWorkflowRunCovered(run, coverage)) continue;
      if (checkRunsDenied && run.id !== null) {
        let jobsRead = false;
        try {
          const rawJobs = await this.restListWrapped(
            `repos/${context.owner}/${context.repo}/actions/runs/${run.id}/jobs`,
            "jobs"
          );
          if (rawJobs.length > 0) {
            for (let jobIndex = 0; jobIndex < rawJobs.length; jobIndex += 1) {
              checks.push(mapRestActionsJob(rawJobs[jobIndex], jobIndex, run));
            }
            jobsRead = true;
          }
        } catch (error) {
          if (!isRestPermissionDenial(error)) throw error;
        }
        if (jobsRead) continue;
      }
      checks.push(
        mapCheckRunState(run.status, run.conclusion, {
          name: run.name,
          description: "",
          link: run.htmlUrl,
          workflow: run.name,
        })
      );
    }
    let combinedStatusState: NonNullRollupState | null = null;
    let hasCommitStatuses = false;
    let statusIndex = 0;
    for (let page = 1; page <= MAX_REST_PAGES; page += 1) {
      const url =
        page === 1
          ? `repos/${context.owner}/${context.repo}/commits/${sha}/status?per_page=100`
          : `repos/${context.owner}/${context.repo}/commits/${sha}/status?per_page=100&page=${page}`;
      let statusDoc: Record<string, unknown>;
      try {
        statusDoc = record(
          await this.runJson(["gh", "api", url]),
          "status"
        );
      } catch (error) {
        if (!isRestPermissionDenial(error)) throw error;
        this.unobservableExternalCheckPrs.add(context.number);
        break;
      }
      combinedStatusState = mergeCombinedStatusState(
        combinedStatusState,
        parseRestCombinedStatusState(statusDoc.state, "status.state")
      );
      const statuses = list(statusDoc.statuses, "status.statuses");
      if (statuses.length > 0) hasCommitStatuses = true;
      for (const item of statuses) {
        checks.push(mapRestCommitStatus(item, statusIndex));
        statusIndex += 1;
      }
      if (statuses.length < 100) break;
    }
    return { checks, combinedStatusState, hasCommitStatuses };
  }

  private async restListAll(basePath: string): Promise<readonly unknown[]> {
    const items: unknown[] = [];
    for (let page = 1; page <= MAX_REST_PAGES; page += 1) {
      const url =
        page === 1
          ? `${basePath}?per_page=100`
          : `${basePath}?per_page=100&page=${page}`;
      const pageItems = list(
        await this.runJson(["gh", "api", url]),
        basePath
      );
      items.push(...pageItems);
      if (pageItems.length < 100) break;
    }
    return items;
  }

  private async restReviewThreadPage(
    context: T.PrContext
  ): Promise<T.ReviewThreadPage> {
    const sha = await this.resolveHeadSha(context, "threads");
    const prefix = `repos/${context.owner}/${context.repo}`;
    const [rawComments, rawReviews, rawIssueComments] = await Promise.all([
      this.restListAll(`${prefix}/pulls/${context.number}/comments`),
      this.restListAll(`${prefix}/pulls/${context.number}/reviews`),
      this.restListAll(`${prefix}/issues/${context.number}/comments`),
    ]);
    const grouped = new Map<number, RestInlineComment[]>();
    const inlineReviewIds = new Set<number>();
    const inlineBugbotReviewIds = new Set<number>();
    const inlineBugbotCommitIds = new Set<string>();
    const inlineBugbotPassKeys = new Set<string>();
    const seenPassKeys = new Set<string>();
    const seenBugbotBugIds = new Set<string>();
    for (let index = 0; index < rawComments.length; index += 1) {
      const object = record(rawComments[index], `pull_comments[${index}]`);
      const id = nullableOptionalInt(object.id, `pull_comments[${index}].id`);
      if (id === null) missing(`pull_comments[${index}].id`, object.id);
      const replyTo = nullableOptionalInt(
        object.in_reply_to_id,
        `pull_comments[${index}].in_reply_to_id`
      );
      const rootId = replyTo ?? id;
      const pullRequestReviewId = nullableOptionalInt(
        object.pull_request_review_id,
        `pull_comments[${index}].pull_request_review_id`
      );
      if (pullRequestReviewId !== null)
        inlineReviewIds.add(pullRequestReviewId);
      const commitId = nullableOptionalString(
        object.commit_id,
        `pull_comments[${index}].commit_id`
      );
      const originalCommitId = nullableOptionalString(
        object.original_commit_id,
        `pull_comments[${index}].original_commit_id`
      );
      const line = nullableOptionalInt(
        object.line,
        `pull_comments[${index}].line`
      );
      const originalLine = nullableOptionalInt(
        object.original_line,
        `pull_comments[${index}].original_line`
      );
      const entry: RestInlineComment = {
        id,
        pullRequestReviewId,
        commitId,
        originalCommitId,
        comment: {
          authorLogin: parseRestAuthorLogin(
            object.user,
            `pull_comments[${index}].user`
          ),
          body: string(object.body, `pull_comments[${index}].body`),
          path: nullableOptionalString(
            object.path,
            `pull_comments[${index}].path`
          ),
          line: line ?? originalLine,
          createdAt: string(
            object.created_at,
            `pull_comments[${index}].created_at`
          ),
        },
      };
      const existing = grouped.get(rootId);
      if (existing === undefined) grouped.set(rootId, [entry]);
      else existing.push(entry);
    }
    const threads: T.RawReviewThread[] = [];
    for (const [rootId, group] of grouped.entries()) {
      group.sort((a, b) =>
        a.comment.createdAt < b.comment.createdAt
          ? -1
          : a.comment.createdAt > b.comment.createdAt
            ? 1
            : a.id - b.id
      );
      const first = group[0];
      const key = passKey(first.comment);
      if (key !== null) seenPassKeys.add(key);
      for (const item of group) {
        for (const bugId of extractBugbotBugIds(item.comment.body))
          seenBugbotBugIds.add(bugId);
      }
      if (isBugbot(first.comment)) {
        const inlineCommitId = first.commitId ?? first.originalCommitId;
        if (inlineCommitId !== null && inlineCommitId.length > 0)
          inlineBugbotCommitIds.add(inlineCommitId);
        for (const item of group) {
          if (item.pullRequestReviewId !== null && isBugbot(item.comment))
            inlineBugbotReviewIds.add(item.pullRequestReviewId);
        }
        if (key !== null) inlineBugbotPassKeys.add(key);
      }
      threads.push({
        id: `rest-thread:${rootId}`,
        firstComment: first.comment,
        resolved: false,
      });
    }
    const decisiveReviews = new Map<string, RestDecisiveReview>();
    const bugbotCommentReviews: {
      readonly id: number;
      readonly commitId: string;
      readonly comment: T.ReviewComment;
    }[] = [];
    for (let index = 0; index < rawReviews.length; index += 1) {
      const object = record(rawReviews[index], `reviews[${index}]`);
      const id = nullableOptionalInt(object.id, `reviews[${index}].id`);
      if (id === null) missing(`reviews[${index}].id`, object.id);
      const commitId = nullableOptionalString(
        object.commit_id,
        `reviews[${index}].commit_id`
      );
      if (commitId !== sha) continue;
      if (inlineBugbotReviewIds.has(id)) inlineBugbotCommitIds.add(commitId);
      const state = string(object.state, `reviews[${index}].state`);
      const body =
        nullableOptionalString(object.body, `reviews[${index}].body`) ?? "";
      const authorLogin = parseRestAuthorLogin(
        object.user,
        `reviews[${index}].user`
      );
      const createdAt =
        nullableOptionalString(
          object.submitted_at,
          `reviews[${index}].submitted_at`
        ) ?? "";
      const comment: T.ReviewComment = {
        authorLogin,
        body:
          body || (state === "CHANGES_REQUESTED" ? "Changes requested" : ""),
        path: null,
        line: null,
        createdAt,
      };
      if (
        state === "APPROVED" ||
        state === "CHANGES_REQUESTED" ||
        state === "DISMISSED"
      ) {
        const authorKey = authorLogin ?? `anonymous:${id}`;
        const candidate: RestDecisiveReview = {
          id,
          state,
          body,
          submittedAt: createdAt,
          comment,
        };
        const current = decisiveReviews.get(authorKey);
        if (
          current === undefined ||
          candidate.submittedAt > current.submittedAt ||
          (candidate.submittedAt === current.submittedAt &&
            candidate.id > current.id)
        ) {
          decisiveReviews.set(authorKey, candidate);
        }
        continue;
      }
      if (
        state !== "PENDING" &&
        !inlineReviewIds.has(id) &&
        body.trim().length > 0 &&
        isBugbot(comment)
      ) {
        bugbotCommentReviews.push({ id, commitId, comment });
      }
    }
    for (const review of decisiveReviews.values()) {
      if (review.state !== "CHANGES_REQUESTED") continue;
      if (inlineReviewIds.has(review.id) && !review.body.trim()) continue;
      const key = passKey(review.comment);
      if (key !== null) seenPassKeys.add(key);
      for (const bugId of extractBugbotBugIds(review.comment.body))
        seenBugbotBugIds.add(bugId);
      threads.push({
        id: `rest-review:${review.id}`,
        firstComment: review.comment,
        resolved: false,
      });
    }
    for (const review of bugbotCommentReviews) {
      const key = passKey(review.comment);
      const bugIds = extractBugbotBugIds(review.comment.body);
      const coveredByInline =
        inlineBugbotCommitIds.has(review.commitId) ||
        (key !== null && inlineBugbotPassKeys.has(key));
      if (isNonBlockingBugbotSummary(review.comment.body, coveredByInline))
        continue;
      if (bugIds.length > 0) {
        if (bugIds.every((bugId) => seenBugbotBugIds.has(bugId))) continue;
        for (const bugId of bugIds) seenBugbotBugIds.add(bugId);
        if (key !== null) seenPassKeys.add(key);
      } else if (key !== null) {
        if (seenPassKeys.has(key)) continue;
        seenPassKeys.add(key);
      }
      threads.push({
        id: `rest-review:${review.id}`,
        firstComment: review.comment,
        resolved: false,
      });
    }
    const degradedReasons: string[] = [];
    for (let index = 0; index < rawIssueComments.length; index += 1) {
      const object = record(
        rawIssueComments[index],
        `issue_comments[${index}]`
      );
      const id = nullableOptionalInt(object.id, `issue_comments[${index}].id`);
      if (id === null) missing(`issue_comments[${index}].id`, object.id);
      const body = string(object.body, `issue_comments[${index}].body`);
      const comment: T.ReviewComment = {
        authorLogin: parseRestAuthorLogin(
          object.user,
          `issue_comments[${index}].user`
        ),
        body,
        path: null,
        line: null,
        createdAt: string(
          object.created_at,
          `issue_comments[${index}].created_at`
        ),
      };
      const degraded = detectDegradedBotBanner(comment.authorLogin, body);
      if (degraded !== null) degradedReasons.push(degraded);
      if (!isBugbot(comment)) continue;
      const key = passKey(comment);
      const bugIds = extractBugbotBugIds(body);
      const mentionedCommit = extractReviewedCommitSha(body);
      const coveredByInline =
        (key !== null && inlineBugbotPassKeys.has(key)) ||
        (mentionedCommit !== null &&
          hasMatchingCommitId(inlineBugbotCommitIds, mentionedCommit));
      if (isNonBlockingBugbotSummary(body, coveredByInline)) continue;
      if (bugIds.length > 0) {
        if (bugIds.every((bugId) => seenBugbotBugIds.has(bugId))) continue;
        for (const bugId of bugIds) seenBugbotBugIds.add(bugId);
        if (key !== null) seenPassKeys.add(key);
      } else if (key !== null) {
        if (seenPassKeys.has(key)) continue;
        seenPassKeys.add(key);
      }
      threads.push({
        id: `rest-issue-comment:${id}`,
        firstComment: comment,
        resolved: false,
      });
    }
    this.recordDegradedReviewReasons(context.number, degradedReasons);
    return { threads, endCursor: null };
  }

  private async restCommitRollups(
    context: T.PrContext
  ): Promise<readonly T.CommitRollup[]> {
    const rawCommits = await this.restListAll(
      `repos/${context.owner}/${context.repo}/pulls/${context.number}/commits`
    );
    const oids = rawCommits.map((item, index) =>
      string(at(item, ["sha"]), `pull.commits[${index}].sha`)
    );
    const headSha = await this.resolveHeadSha(context, "rollups");
    const snapshot = await this.restRollupSnapshot(context, headSha);
    const headState = aggregateRollupState(
      snapshot.checks,
      snapshot.combinedStatusState,
      snapshot.hasCommitStatuses
    );
    const rollups: T.CommitRollup[] = oids.map((oid) => ({
      oid,
      state: oid === headSha ? headState : null,
    }));
    if (!oids.includes(headSha))
      rollups.push({ oid: headSha, state: headState });
    return rollups;
  }

  async originRepo(): Promise<T.Repository | null> {
    const result = await this.runner(["git", "remote", "get-url", "origin"]);
    return result.code === 0 ? parseRemote(result.stdout) : null;
  }
  async currentPr(pr: T.PrNumber | null): Promise<T.PrContext> {
    const argv: [string, ...string[]] = ["gh", "pr", "view"];
    if (pr !== null) argv.push(String(pr));
    argv.push("--json", "number,url");
    const object = record(await this.runJson(argv), "current PR");
    const parsed = parsePrUrl(string(object.url, "current PR.url"));
    return {
      ...parsed,
      number: pr ?? parsePrNumber(object.number, "current PR.number"),
    };
  }
  async pullRequest(context: T.PrContext): Promise<T.PullRequestFacts> {
    const facts = parsePullRequest(
      await this.runJson([
        "gh",
        "pr",
        "view",
        String(context.number),
        "--repo",
        `${context.owner}/${context.repo}`,
        "--json",
        "mergeable,mergeStateStatus,reviewDecision,headRefOid,headRefName,baseRefName,state,mergedAt,isDraft",
      ]),
      context
    );
    const key = prCacheKey(context);
    if (facts.headRefOid !== null)
      this.headShaCache.set(key, { sha: facts.headRefOid, usedBy: new Set() });
    else this.headShaCache.delete(key);
    return facts;
  }
  async openPullRequests(
    repository: T.Repository
  ): Promise<readonly T.OpenPullRequest[]> {
    const value = await this.runJson([
      "gh",
      "pr",
      "list",
      "--repo",
      `${repository.owner}/${repository.repo}`,
      "--state",
      "open",
      "--limit",
      "300",
      "--json",
      "number,headRefName,baseRefName,isCrossRepository",
    ]);
    return list(value, "open PRs").map((item, index) => {
      const object = record(item, `open PRs[${index}]`);
      if (typeof object.isCrossRepository !== "boolean")
        missing(`open PRs[${index}].isCrossRepository`, object.isCrossRepository);
      return {
        isCrossRepository: object.isCrossRepository,
        number: parsePrNumber(object.number, `open PRs[${index}].number`),
        headRefName: string(
          object.headRefName,
          `open PRs[${index}].headRefName`
        ),
        baseRefName: string(
          object.baseRefName,
          `open PRs[${index}].baseRefName`
        ),
      };
    });
  }
  async checksFastPath(context: T.PrContext): Promise<T.ChecksFastPath> {
    const result = await this.runner([
      "gh",
      "pr",
      "checks",
      String(context.number),
      "--repo",
      `${context.owner}/${context.repo}`,
      "--json",
      "name,state,description,link,workflow,bucket",
    ]);
    if ([0, 1, 8].includes(result.code) && result.stdout.trim()) {
      try {
        const value = parseJson(result.stdout, "gh pr checks");
        if (Array.isArray(value)) {
          const checks = value.map(parseFastCheck);
          if (checks.length > 0) {
            this.unobservableExternalCheckPrs.delete(context.number);
          }
          return { kind: "checks", checks };
        }
      } catch (error) {
        if (!(error instanceof WatcherQueryError)) throw error;
      }
    }
    return { kind: "unusable", exitCode: result.code, stderr: result.stderr };
  }
  async checkRollupPage(
    context: T.PrContext,
    after: string | null
  ): Promise<T.RollupPage> {
    const argv = graphqlArgs(PR_CHECK_ROLLUP_QUERY, context);
    if (after !== null) argv.push("-f", `after=${after}`);
    try {
      const value = await this.runJson(argv);
      if (hasGraphqlErrors(value)) throw graphqlError(value.errors);
      const commits = list(
        at(value, ["data", "repository", "pullRequest", "commits", "nodes"]),
        "commits.nodes"
      );
      if (commits.length === 0) return { checks: [], endCursor: null };
      const commit = record(
        at(commits[commits.length - 1], ["commit"]),
        "commit"
      );
      if (commit.statusCheckRollup === null) {
        if (after !== null) missing("commit.statusCheckRollup", null);
      } else {
        const contexts = record(
          at(commit, ["statusCheckRollup", "contexts"]),
          "contexts"
        );
        const checks = list(contexts.nodes, "contexts.nodes")
          .map(mapRollupNode)
          .filter((check): check is T.Check => check !== null);
        const page = record(contexts.pageInfo, "contexts.pageInfo");
        if (typeof page.hasNextPage !== "boolean")
          missing("contexts.pageInfo.hasNextPage", page.hasNextPage);
        const cursor = optionalString(
          page.endCursor,
          "contexts.pageInfo.endCursor"
        );
        this.unobservableExternalCheckPrs.delete(context.number);
        return {
          checks,
          endCursor: page.hasNextPage && cursor ? cursor : null,
        };
      }
    } catch (error) {
      if (after !== null || !isGraphqlRejection(error, "rollup")) throw error;
    }
    const snapshot = await this.restRollupSnapshot(context);
    return { checks: snapshot.checks, endCursor: null };
  }
  async reviewThreadPage(
    context: T.PrContext,
    after: string | null
  ): Promise<T.ReviewThreadPage> {
    const argv = graphqlArgs(REVIEW_THREADS_QUERY, context);
    if (after !== null) argv.push("-f", `after=${after}`);
    try {
      const value = await this.runJson(argv);
      if (hasGraphqlErrors(value)) throw graphqlError(value.errors);
      const parsed = parseReviewThreadPage(value);
      if (after === null) {
        const degradedReasons: string[] = [];
        try {
          const prObj = at(value, ["data", "repository", "pullRequest"]);
          if (prObj && typeof prObj === "object" && "comments" in prObj) {
            const nodes = list(
              at(prObj, ["comments", "nodes"]),
              "pullRequest.comments.nodes"
            );
            for (const rawNode of nodes) {
              if (!rawNode || typeof rawNode !== "object") continue;
              const node = rawNode as Record<string, unknown>;
              const body = typeof node.body === "string" ? node.body : "";
              const authorObj =
                node.author && typeof node.author === "object"
                  ? (node.author as Record<string, unknown>)
                  : null;
              const login =
                authorObj && typeof authorObj.login === "string"
                  ? authorObj.login
                  : null;
              const degraded = detectDegradedBotBanner(login, body);
              if (degraded !== null) degradedReasons.push(degraded);
            }
          }
        } catch {
          // Optional comments field absent or malformed in partial responses.
        }
        this.recordDegradedReviewReasons(context.number, degradedReasons);
      }
      return parsed;
    } catch (error) {
      if (after !== null || !isGraphqlRejection(error, "threads")) throw error;
    }
    return this.restReviewThreadPage(context);
  }
  async commitRollups(
    context: T.PrContext
  ): Promise<readonly T.CommitRollup[]> {
    try {
      const value = await this.runJson(
        graphqlArgs(PR_COMMIT_STATUS_QUERY, context)
      );
      if (hasGraphqlErrors(value)) throw graphqlError(value.errors);
      const commits = list(
        at(value, ["data", "repository", "pullRequest", "commits", "nodes"]),
        "commits.nodes"
      );
      const parsed = commits.map((item, index) => {
        const commit = record(at(item, ["commit"]), `commits[${index}].commit`);
        const rollup = commit.statusCheckRollup;
        return {
          oid: string(commit.oid, `commits[${index}].oid`),
          state:
            rollup === null
              ? null
              : nullableEnum(
                  at(rollup, ["state"]),
                  ROLLUP_STATES,
                  `commits[${index}].statusCheckRollup.state`
                ),
        };
      });
      if (!(parsed.length > 0 && parsed.every((commit) => commit.state === null)))
        return parsed;
    } catch (error) {
      if (!isGraphqlRejection(error, "rollup")) throw error;
    }
    return this.restCommitRollups(context);
  }
}

export async function resolveChecks(
  reader: T.GitHubReader,
  context: T.PrContext
): Promise<T.CheckRead> {
  const fast = await reader.checksFastPath(context);
  const direct = fast.kind === "checks" ? nonEmpty(fast.checks) : null;
  if (direct !== null) return { source: "gh-pr-checks", checks: direct };
  const checks: T.Check[] = [];
  let after: string | null = null;
  do {
    const page = await reader.checkRollupPage(context, after);
    checks.push(...page.checks);
    after = page.endCursor;
  } while (after !== null);
  const fallback = nonEmpty(checks);
  if (fallback !== null) return { source: "graphql-rollup", checks: fallback };
  const suffix =
    fast.kind === "unusable"
      ? `fast path exit=${fast.exitCode}; GraphQL rollup was empty${firstLine(fast.stderr) ? `; ${firstLine(fast.stderr)}` : ""}`
      : "fast path and GraphQL rollup were empty";
  throw new ChecksUnavailable(`could not read PR checks: ${suffix}`);
}
export async function resolveReviewThreads(
  reader: T.GitHubReader,
  context: T.PrContext
): Promise<readonly T.ReviewThread[]> {
  const threads: T.RawReviewThread[] = [];
  let after: string | null = null;
  do {
    const page = await reader.reviewThreadPage(context, after);
    threads.push(...page.threads);
    after = page.endCursor;
  } while (after !== null);
  return buildReviewThreads(threads);
}
export async function resolveContext(args: {
  readonly reader: T.GitHubReader;
  readonly owner: string | null;
  readonly repo: string | null;
  readonly pr: T.PrNumber | null;
}): Promise<T.PrContext> {
  if (args.pr !== null && args.owner !== null && args.repo !== null)
    return { owner: args.owner, repo: args.repo, number: args.pr };
  if (args.pr !== null) {
    const origin = await args.reader.originRepo();
    if (origin !== null)
      return {
        owner: args.owner ?? origin.owner,
        repo: args.repo ?? origin.repo,
        number: args.pr,
      };
  }
  const inferred = await args.reader.currentPr(args.pr);
  return {
    owner: args.owner ?? inferred.owner,
    repo: args.repo ?? inferred.repo,
    number: args.pr ?? inferred.number,
  };
}
export function orderStack(
  context: T.PrContext,
  open: readonly T.OpenPullRequest[]
): T.NonEmpty<T.PrContext> {
  const byNumber = new Map(open.map((pr) => [pr.number, pr]));
  // A base ref belongs to this repository. A fork head with the same name
  // cannot be its parent, even when that name is the default branch.
  const byHead = new Map(
    open.filter((pr) => !pr.isCrossRepository).map((pr) => [pr.headRefName, pr])
  );
  const children = new Map<string, T.OpenPullRequest[]>();
  for (const pr of open)
    children.set(pr.baseRefName, [...(children.get(pr.baseRefName) ?? []), pr]);
  for (const values of children.values())
    values.sort((a, b) => a.number - b.number);
  const start = byNumber.get(context.number);
  if (start === undefined) return [context];
  const down: T.OpenPullRequest[] = [];
  let current = start;
  while (byHead.has(current.baseRefName)) {
    const parent = byHead.get(current.baseRefName);
    if (parent === undefined) break;
    down.push(parent);
    current = parent;
  }
  const seen = new Set<T.PrNumber>([
    ...down.map((pr) => pr.number),
    start.number,
  ]);
  const up: T.OpenPullRequest[] = [];
  const visit = (parent: T.OpenPullRequest): void => {
    if (parent.isCrossRepository) return;
    for (const child of children.get(parent.headRefName) ?? []) {
      if (seen.has(child.number)) continue;
      seen.add(child.number);
      up.push(child);
      visit(child);
    }
  };
  visit(start);
  return (
    nonEmpty(
      [...down.reverse(), start, ...up].map((pr) => ({
        ...context,
        number: pr.number,
      }))
    ) ?? [context]
  );
}
export async function discoverStack(
  reader: T.GitHubReader,
  context: T.PrContext
): Promise<T.NonEmpty<T.PrContext>> {
  return orderStack(context, await reader.openPullRequests(context));
}
