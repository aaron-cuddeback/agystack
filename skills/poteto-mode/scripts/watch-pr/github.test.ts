import { describe, expect, it } from "bun:test";
import { spawnSync } from "node:child_process";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import {
  ChecksUnavailable,
  type GhRunner,
  GhGitHubReader,
  WatcherQueryError,
  buildReviewThreads,
  mapRollupNode,
  orderStack,
  parseFastCheck,
  parsePullRequest,
  parseReviewThreadPage,
  resolveChecks,
  resolveContext,
  resolveReviewThreads,
} from "./github.ts";
import { readSnapshot } from "./policy.ts";
import {
  fakeReader,
  failedCheck,
  passingCheck,
  pendingCheck,
} from "./fakes.test-helper.ts";
import { parsePrNumber } from "./types.ts";

const context = {
  owner: "owner",
  repo: "repo",
  number: parsePrNumber(42),
};

describe("checks fallback chain", () => {
  it("uses a non-empty fast-path result without a rollup query", async () => {
    const reader = fakeReader({
      fastPath: { kind: "checks", checks: [passingCheck("fast")] },
    });
    const read = await resolveChecks(reader, context);
    expect(read.source).toBe("gh-pr-checks");
    expect(read.checks.map((check) => check.name)).toEqual(["fast"]);
    expect(reader.calls).toEqual(["checksFastPath"]);
  });

  it("paginates GraphQL when the fast path is unusable", async () => {
    const reader = fakeReader({
      fastPath: { kind: "unusable", exitCode: 8, stderr: "" },
      rollupPages: [
        { checks: [passingCheck("first")], endCursor: "next" },
        { checks: [failedCheck("second")], endCursor: null },
      ],
    });
    const read = await resolveChecks(reader, context);
    expect(read.source).toBe("graphql-rollup");
    expect(read.checks.map((check) => check.name)).toEqual(["first", "second"]);
    expect(reader.calls).toEqual([
      "checksFastPath",
      "checkRollupPage:null",
      "checkRollupPage:next",
    ]);
  });

  it("falls back when valid fast-path JSON represented an empty list", async () => {
    const reader = fakeReader({
      fastPath: { kind: "checks", checks: [] },
      rollupPages: [{ checks: [pendingCheck("fallback")], endCursor: null }],
    });
    expect((await resolveChecks(reader, context)).checks[0].name).toBe(
      "fallback"
    );
    expect(reader.calls).toEqual(["checksFastPath", "checkRollupPage:null"]);
  });

  it("fails closed when both paths are empty", async () => {
    const reader = fakeReader({
      fastPath: {
        kind: "unusable",
        exitCode: 8,
        stderr: "credential cannot read checks",
      },
    });
    await expect(resolveChecks(reader, context)).rejects.toBeInstanceOf(
      ChecksUnavailable
    );
    expect(reader.calls).toEqual(["checksFastPath", "checkRollupPage:null"]);
  });
});

describe("rollup node mapping", () => {
  it("maps terminal and non-terminal CheckRun states fail closed", () => {
    const cases = [
      ["IN_PROGRESS", null, "pending", "PENDING"],
      ["COMPLETED", "SUCCESS", "passed", "SUCCESS"],
      ["COMPLETED", "NEUTRAL", "skipped", "NEUTRAL"],
      ["COMPLETED", "SKIPPED", "skipped", "SKIPPED"],
      ["COMPLETED", "ACTION_REQUIRED", "failed", "ACTION_REQUIRED"],
      ["COMPLETED", "TIMED_OUT", "failed", "FAILURE"],
      ["COMPLETED", "FUTURE_VALUE", "failed", "FAILURE"],
    ] as const;
    for (const [status, conclusion, kind, reportedState] of cases) {
      expect(
        mapRollupNode({
          __typename: "CheckRun",
          name: "ci",
          status,
          conclusion,
        })
      ).toMatchObject({ kind, reportedState });
    }
  });

  it("classifies an in-progress Code Review Gate from the rollup as the gate", () => {
    expect(
      mapRollupNode({
        __typename: "CheckRun",
        name: "Code Review Gate",
        status: "IN_PROGRESS",
        conclusion: null,
      })
    ).toMatchObject({ kind: "code-review-gate" });
    expect(
      mapRollupNode({
        __typename: "StatusContext",
        context: "Code Review Gate",
        state: "PENDING",
      })
    ).toMatchObject({ kind: "code-review-gate" });
  });

  it("classifies a Code Review Gate waiting on an owner approval as the gate", () => {
    expect(
      mapRollupNode({
        __typename: "CheckRun",
        name: "Code Review Gate",
        status: "COMPLETED",
        conclusion: "ACTION_REQUIRED",
        description: "1 of 2 policies",
      })
    ).toMatchObject({
      kind: "code-review-gate",
      reportedState: "ACTION_REQUIRED",
    });
  });

  it("classifies a fast-path Code Review Gate waiting on an owner approval as the gate", () => {
    expect(
      parseFastCheck({
        name: "Code Review Gate",
        state: "ACTION_REQUIRED",
        bucket: "fail",
      })
    ).toMatchObject({
      kind: "code-review-gate",
      reportedState: "ACTION_REQUIRED",
    });
    expect(
      parseFastCheck({ name: "ci", state: "ACTION_REQUIRED", bucket: "fail" })
    ).toMatchObject({ kind: "failed", reportedState: "ACTION_REQUIRED" });
  });

  it("maps StatusContext states and drops unknown typenames", () => {
    expect(
      mapRollupNode({
        __typename: "StatusContext",
        context: "ci",
        state: "EXPECTED",
      })
    ).toMatchObject({ kind: "pending", reportedState: "PENDING" });
    expect(
      mapRollupNode({
        __typename: "StatusContext",
        context: "ci",
        state: "FUTURE_VALUE",
      })
    ).toMatchObject({ kind: "failed", reportedState: "FUTURE_VALUE" });
    expect(mapRollupNode({ __typename: "FutureNode" })).toBeNull();
  });
});

describe("closed enum parsing", () => {
  const rawPullRequest = {
    mergeable: "MERGEABLE",
    mergeStateStatus: "CLEAN",
    reviewDecision: "APPROVED",
    headRefOid: "head",
    headRefName: "feature",
    baseRefName: "main",
    state: "OPEN",
    mergedAt: null,
    isDraft: false,
  };

  it("accepts mergeStateStatus CONFLICTING", () => {
    expect(
      parsePullRequest(
        { ...rawPullRequest, mergeStateStatus: "CONFLICTING" },
        context
      ).mergeStateStatus
    ).toBe("CONFLICTING");
  });

  it("reads gh's empty reviewDecision as no decision rather than a parse failure", () => {
    expect(
      parsePullRequest({ ...rawPullRequest, reviewDecision: "" }, context)
        .reviewDecision
    ).toBeNull();
  });

  it("still rejects an unknown reviewDecision", () => {
    expect(() =>
      parsePullRequest({ ...rawPullRequest, reviewDecision: "MAYBE" }, context)
    ).toThrow(WatcherQueryError);
  });

  it("rejects unknown enum values as retryable errors carrying the raw value", () => {
    try {
      parsePullRequest(
        { ...rawPullRequest, mergeStateStatus: "FUTURE_STATE" },
        context
      );
      throw new Error("expected parser to throw");
    } catch (error) {
      expect(error).toBeInstanceOf(WatcherQueryError);
      if (!(error instanceof WatcherQueryError)) throw error;
      expect(error.failure).toMatchObject({
        kind: "missing-key",
        retryable: true,
        rawValue: '"FUTURE_STATE"',
      });
    }
  });
});

it("annotates Bugbot threads with distinct review-pass counts", () => {
  const response = {
    data: {
      repository: {
        pullRequest: {
          reviewThreads: {
            pageInfo: { hasNextPage: false, endCursor: null },
            nodes: [
              {
                id: "one",
                isResolved: false,
                comments: {
                  nodes: [
                    {
                      body: "RUN_ID: run-1",
                      createdAt: "now",
                      path: "a.ts",
                      line: 1,
                      author: { login: "bugbot" },
                    },
                  ],
                },
              },
              {
                id: "two",
                isResolved: false,
                comments: {
                  nodes: [
                    {
                      body: "CURSOR_AUTOMATION_ID: run-2 severity high",
                      createdAt: "now",
                      path: null,
                      line: null,
                      author: { login: "cursor" },
                    },
                  ],
                },
              },
              {
                id: "resolved",
                isResolved: true,
                comments: {
                  nodes: [
                    {
                      body: "RUN_ID: run-3",
                      createdAt: "now",
                      path: null,
                      line: null,
                      author: { login: "bugbot" },
                    },
                  ],
                },
              },
            ],
          },
        },
      },
    },
  };
  const threads = buildReviewThreads(parseReviewThreadPage(response).threads);
  expect(threads).toHaveLength(2);
  expect(threads.map((thread) => thread.isBugbot)).toEqual([true, true]);
  expect(threads.map((thread) => thread.bugbotReviewPasses)).toEqual([3, 3]);
});

describe("review thread pagination", () => {
  const thread = (id: string, resolved = false) => ({
    id,
    firstComment: {
      authorLogin: "someone",
      body: "please fix",
      path: "a.ts",
      line: 1,
      createdAt: "now",
    },
    resolved,
  });

  it("keeps walking pages until the cursor is exhausted", async () => {
    const reader = fakeReader({
      threadPages: [
        { threads: [thread("one")], endCursor: "next" },
        { threads: [thread("two")], endCursor: "last" },
        { threads: [thread("three")], endCursor: null },
      ],
    });
    const threads = await resolveReviewThreads(reader, context);
    expect(threads.map((item) => item.id)).toEqual(["one", "two", "three"]);
    expect(reader.calls).toEqual([
      "reviewThreadPage:null",
      "reviewThreadPage:next",
      "reviewThreadPage:last",
    ]);
  });

  it("sees an unresolved thread that sits past the first page", async () => {
    const reader = fakeReader({
      threadPages: [
        { threads: [thread("early", true)], endCursor: "next" },
        { threads: [thread("late")], endCursor: null },
      ],
    });
    const threads = await resolveReviewThreads(reader, context);
    expect(threads.map((item) => item.id)).toEqual(["late"]);
  });

  it("stops after a single page when the cursor is exhausted", async () => {
    const reader = fakeReader({
      threadPages: [{ threads: [thread("only")], endCursor: null }],
    });
    expect((await resolveReviewThreads(reader, context)).length).toBe(1);
    expect(reader.calls).toEqual(["reviewThreadPage:null"]);
  });

  it("counts Bugbot review passes across every page", async () => {
    const bugbot = (id: string, runId: string) => ({
      id,
      firstComment: {
        authorLogin: "bugbot",
        body: `RUN_ID: ${runId}`,
        path: "a.ts",
        line: 1,
        createdAt: "now",
      },
      resolved: false,
    });
    const reader = fakeReader({
      threadPages: [
        { threads: [bugbot("one", "run-1")], endCursor: "next" },
        { threads: [bugbot("two", "run-2")], endCursor: null },
      ],
    });
    const threads = await resolveReviewThreads(reader, context);
    expect(threads.map((item) => item.bugbotReviewPasses)).toEqual([2, 2]);
  });

  it("drops resolved threads from later pages too", async () => {
    const reader = fakeReader({
      threadPages: [
        { threads: [thread("one")], endCursor: "next" },
        { threads: [thread("two", true)], endCursor: null },
      ],
    });
    expect(
      (await resolveReviewThreads(reader, context)).map((item) => item.id)
    ).toEqual(["one"]);
  });

  it("rejects a page that omits pageInfo instead of assuming one page", async () => {
    const response = {
      data: {
        repository: {
          pullRequest: { reviewThreads: { nodes: [] } },
        },
      },
    };
    expect(() => parseReviewThreadPage(response)).toThrow(WatcherQueryError);
  });
});

describe("context and stack discovery", () => {
  it("returns a fully explicit context without any reader call", async () => {
    const reader = fakeReader();
    expect(
      await resolveContext({
        reader,
        owner: "explicit",
        repo: "repo",
        pr: context.number,
      })
    ).toEqual({ owner: "explicit", repo: "repo", number: context.number });
    expect(reader.calls).toEqual([]);
  });

  it("uses the local origin before currentPr for an explicit number", async () => {
    const reader = fakeReader({ origin: { owner: "local", repo: "checkout" } });
    expect(
      await resolveContext({
        reader,
        owner: null,
        repo: null,
        pr: context.number,
      })
    ).toEqual({ owner: "local", repo: "checkout", number: context.number });
    expect(reader.calls).toEqual(["originRepo"]);
  });

  it("orders the connected stack bottom-to-top", () => {
    const ordered = orderStack(context, [
      {
        number: parsePrNumber(41),
        headRefName: "base-feature",
        isCrossRepository: false,
        baseRefName: "main",
      },
      {
        number: context.number,
        headRefName: "feature",
        isCrossRepository: false,
        baseRefName: "base-feature",
      },
      {
        number: parsePrNumber(43),
        headRefName: "upstack",
        isCrossRepository: false,
        baseRefName: "feature",
      },
    ]);
    expect(ordered.map((item) => Number(item.number))).toEqual([41, 42, 43]);
  });

  it("does not use a fork's same-named head as a stack parent", () => {
    const ordered = orderStack(context, [
      { number: parsePrNumber(41), headRefName: "base-feature", baseRefName: "main", isCrossRepository: true },
      { number: context.number, headRefName: "feature", baseRefName: "base-feature", isCrossRepository: false },
    ]);
    expect(ordered.map((item) => Number(item.number))).toEqual([42]);
  });

  it("does not attach upstream branch children to a fork head", () => {
    const ordered = orderStack(context, [
      { number: context.number, headRefName: "feature", baseRefName: "main", isCrossRepository: true },
      { number: parsePrNumber(43), headRefName: "upstack", baseRefName: "feature", isCrossRepository: false },
    ]);
    expect(ordered.map((item) => Number(item.number))).toEqual([42]);
  });

  it("terminates when an unrelated fork opens main against main", () => {
    const program = `import { orderStack } from ${JSON.stringify(import.meta.dir + "/github.ts")};
      console.log(JSON.stringify(orderStack(${JSON.stringify(context)}, [
        { number: 41, headRefName: "main", baseRefName: "main", isCrossRepository: true },
        { number: 42, headRefName: "feature", baseRefName: "main", isCrossRepository: false }
      ])));`;
    const child = spawnSync(process.execPath, ["-e", program], { encoding: "utf8", timeout: 2000 });
    expect(child.error).toBeUndefined();
    expect(child.status).toBe(0);
    expect(JSON.parse(child.stdout).map((item: { number: number }) => item.number)).toEqual([42]);
  });

  it("requests and parses fork identity from gh before stack discovery", () => {
    const directory = mkdtempSync(join(tmpdir(), "watch-pr-fork-"));
    try {
      writeFileSync(join(directory, "gh"), `#!/bin/sh
case "$*" in
  *number,headRefName,baseRefName,isCrossRepository*) ;;
  *) exit 2 ;;
esac
printf '%s\\n' '[{"number":42,"headRefName":"feature","baseRefName":"main","isCrossRepository":true}]'
`, { mode: 0o755 });
      const program = `import { GhGitHubReader } from ${JSON.stringify(import.meta.dir + "/github.ts")};
        console.log(JSON.stringify(await new GhGitHubReader().openPullRequests({ owner: "owner", repo: "repo" })));`;
      const child = spawnSync(process.execPath, ["-e", program], {
        encoding: "utf8", timeout: 2000,
        env: { ...process.env, PATH: directory + ":" + process.env.PATH },
      });
      expect(child.error).toBeUndefined();
      expect(child.status).toBe(0);
      expect(JSON.parse(child.stdout)).toEqual([
        { number: 42, headRefName: "feature", baseRefName: "main", isCrossRepository: true },
      ]);
    } finally {
      rmSync(directory, { recursive: true, force: true });
    }
  });
});

interface RunnerRoute {
  readonly match: (argv: readonly string[]) => boolean;
  readonly reply: (argv: readonly string[]) => {
    readonly code?: number;
    readonly stdout?: unknown;
    readonly stderr?: string;
  };
}

function createFakeRunner(routes: readonly RunnerRoute[]): {
  readonly runner: GhRunner;
  readonly calls: string[];
} {
  const calls: string[] = [];
  const runner: GhRunner = async (argv) => {
    calls.push(argv.join(" "));
    for (const route of routes) {
      if (!route.match(argv)) continue;
      const result = route.reply(argv);
      return {
        code: result.code ?? 0,
        stdout:
          result.stdout === undefined
            ? ""
            : typeof result.stdout === "string"
              ? result.stdout
              : JSON.stringify(result.stdout),
        stderr: result.stderr ?? "",
      };
    }
    throw new Error(`Unexpected gh invocation: ${argv.join(" ")}`);
  };
  return { runner, calls };
}

function isGraphqlQuery(argv: readonly string[], name: string): boolean {
  return (
    argv[0] === "gh" &&
    argv[1] === "api" &&
    argv[2] === "graphql" &&
    argv.some((arg) => arg.includes(name))
  );
}

function restEndpoint(argv: readonly string[]): string | null {
  return argv[0] === "gh" && argv[1] === "api" && argv[2] !== "graphql"
    ? (argv[2] ?? null)
    : null;
}

describe("scoped-token REST fallbacks", () => {
  it("falls back to REST check-runs, actions/runs, and status on GraphQL FORBIDDEN rejection", async () => {
    const { runner, calls } = createFakeRunner([
      {
        match: (argv) => argv[0] === "gh" && argv[1] === "pr" && argv[2] === "checks",
        reply: () => ({
          code: 1,
          stderr: "Resource not accessible by integration",
        }),
      },
      {
        match: (argv) => isGraphqlQuery(argv, "PrCheckRollup"),
        reply: () => ({
          code: 1,
          stderr: "gh: Resource not accessible by integration (HTTP 403)",
        }),
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => ({ stdout: { head: { sha: "sha-head" } } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-head/check-runs?per_page=100&page=1",
        reply: () => ({
          stdout: {
            check_runs: [
              {
                name: "Cursor Bugbot",
                status: "in_progress",
                conclusion: null,
                details_url: "https://cursor.com/docs/bugbot",
                html_url: "https://github.com/owner/repo/runs/1",
                app: { name: "Cursor", slug: "cursor" },
                check_suite: { id: 1001 },
              },
              {
                name: "test (3.12)",
                status: "completed",
                conclusion: "failure",
                details_url:
                  "https://github.com/owner/repo/actions/runs/500/job/10",
                html_url:
                  "https://github.com/owner/repo/actions/runs/500/job/10",
                app: { name: "GitHub Actions", slug: "github-actions" },
                check_suite: { id: 2001 },
              },
              {
                name: "Code Review Gate",
                status: "completed",
                conclusion: "action_required",
                html_url: "https://github.com/owner/repo/runs/3",
                app: { name: "Review Gate", slug: "review-gate" },
                check_suite: { id: 3001 },
              },
            ],
          },
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/actions/runs?head_sha=sha-head&per_page=100&page=1",
        reply: () => ({
          stdout: {
            workflow_runs: [
              {
                id: 500,
                name: "CI",
                status: "completed",
                conclusion: "failure",
                html_url: "https://github.com/owner/repo/actions/runs/500",
                check_suite_id: 2001,
              },
              {
                id: 501,
                name: "Deploy Preview",
                status: "queued",
                conclusion: null,
                html_url: "https://github.com/owner/repo/actions/runs/501",
                check_suite_id: 2002,
              },
            ],
          },
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-head/status?per_page=100",
        reply: () => ({
          stdout: {
            state: "success",
            statuses: [
              {
                context: "ci/external",
                state: "success",
                target_url: "https://ci.example.com/1",
                description: "All good",
              },
            ],
          },
        }),
      },
    ]);

    const reader = new GhGitHubReader(runner);
    const read = await resolveChecks(reader, context);
    expect(read.source).toBe("graphql-rollup");
    expect(read.checks).toEqual([
      {
        name: "Cursor Bugbot",
        description: "",
        link: "https://cursor.com/docs/bugbot",
        workflow: "Cursor",
        kind: "pending",
        reportedState: "PENDING",
      },
      {
        name: "test (3.12)",
        description: "",
        link: "https://github.com/owner/repo/actions/runs/500/job/10",
        workflow: "GitHub Actions",
        kind: "failed",
        reportedState: "FAILURE",
      },
      {
        name: "Code Review Gate",
        description: "",
        link: "https://github.com/owner/repo/runs/3",
        workflow: "Review Gate",
        kind: "code-review-gate",
        reportedState: "ACTION_REQUIRED",
      },
      {
        name: "Deploy Preview",
        description: "",
        link: "https://github.com/owner/repo/actions/runs/501",
        workflow: "Deploy Preview",
        kind: "pending",
        reportedState: "PENDING",
      },
      {
        name: "ci/external",
        description: "All good",
        link: "https://ci.example.com/1",
        workflow: "",
        kind: "passed",
        reportedState: "SUCCESS",
      },
    ]);
    expect(calls.filter((call) => call.includes("pulls/42"))).toHaveLength(1);
  });

  it("falls back to REST when GraphQL returns exit 0 with null statusCheckRollup", async () => {
    const { runner } = createFakeRunner([
      {
        match: (argv) => isGraphqlQuery(argv, "PrCheckRollup"),
        reply: () => ({
          stdout: {
            data: {
              repository: {
                pullRequest: {
                  commits: {
                    nodes: [{ commit: { statusCheckRollup: null } }],
                  },
                },
              },
            },
          },
        }),
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => ({ stdout: { head: { sha: "sha-null" } } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-null/check-runs?per_page=100&page=1",
        reply: () => ({
          stdout: {
            check_runs: [
              {
                name: "Cursor Bugbot",
                status: "completed",
                conclusion: "success",
                html_url: "https://github.com/owner/repo/runs/9",
                app: { name: "Cursor", slug: "cursor" },
              },
            ],
          },
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/actions/runs?head_sha=sha-null&per_page=100&page=1",
        reply: () => ({ stdout: { workflow_runs: [] } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-null/status?per_page=100",
        reply: () => ({ stdout: { state: "pending", statuses: [] } }),
      },
    ]);

    const reader = new GhGitHubReader(runner);
    const page = await reader.checkRollupPage(context, null);
    expect(page.endCursor).toBeNull();
    expect(page.checks).toHaveLength(1);
    expect(page.checks[0]).toMatchObject({
      name: "Cursor Bugbot",
      kind: "passed",
      reportedState: "SUCCESS",
    });
  });

  it("paginates REST check-runs across multiple pages and refreshes headRefOid on standalone calls", async () => {
    const page1Runs = Array.from({ length: 100 }, (_, index) => ({
      name: `check-${index + 1}`,
      status: "completed",
      conclusion: "success",
      html_url: `https://github.com/owner/repo/runs/${index + 1}`,
    }));
    const { runner, calls } = createFakeRunner([
      {
        match: (argv) => argv[0] === "gh" && argv[1] === "pr" && argv[2] === "checks",
        reply: () => ({ code: 8, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => isGraphqlQuery(argv, "PrCheckRollup"),
        reply: () => ({
          stdout: {
            errors: [{ type: "FORBIDDEN", message: "Resource not accessible by integration" }],
            data: null,
          },
        }),
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => ({ stdout: { head: { sha: "sha-paged" } } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-paged/check-runs?per_page=100&page=1",
        reply: () => ({ stdout: { check_runs: page1Runs } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-paged/check-runs?per_page=100&page=2",
        reply: () => ({
          stdout: {
            check_runs: [
              {
                name: "check-101",
                status: "completed",
                conclusion: "success",
                html_url: "https://github.com/owner/repo/runs/101",
              },
            ],
          },
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/actions/runs?head_sha=sha-paged&per_page=100&page=1",
        reply: () => ({ stdout: { workflow_runs: [] } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-paged/status?per_page=100",
        reply: () => ({ stdout: { state: "pending", statuses: [] } }),
      },
    ]);

    const reader = new GhGitHubReader(runner);
    const page1 = await reader.checkRollupPage(context, null);
    expect(page1.endCursor).toBeNull();
    expect(page1.checks).toHaveLength(101);
    expect(page1.checks[100]?.name).toBe("check-101");

    const resolved = await resolveChecks(reader, context);
    expect(resolved.checks).toHaveLength(101);
    expect(
      calls.filter((call) => call.endsWith("repos/owner/repo/pulls/42"))
    ).toHaveLength(2);
    expect(
      calls.filter((call) => call.includes("actions/runs"))
    ).toHaveLength(2);
  });

  it("sets reviewAutomationRunning via REST Cursor Bugbot check in readSnapshot", async () => {
    const { runner } = createFakeRunner([
      {
        match: (argv) => argv[0] === "gh" && argv[1] === "pr" && argv[2] === "view",
        reply: () => ({
          stdout: {
            mergeable: "MERGEABLE",
            mergeStateStatus: "CLEAN",
            reviewDecision: "APPROVED",
            headRefOid: "sha-snap",
            headRefName: "feature",
            baseRefName: "main",
            state: "OPEN",
            mergedAt: null,
            isDraft: false,
          },
        }),
      },
      {
        match: (argv) => isGraphqlQuery(argv, "ReviewThreads"),
        reply: () => ({
          stdout: {
            data: {
              repository: {
                pullRequest: {
                  reviewThreads: {
                    pageInfo: { hasNextPage: false, endCursor: null },
                    nodes: [],
                  },
                },
              },
            },
          },
        }),
      },
      {
        match: (argv) => argv[0] === "gh" && argv[1] === "pr" && argv[2] === "checks",
        reply: () => ({ code: 1, stderr: "Resource not accessible by integration" }),
      },
      {
        match: (argv) => isGraphqlQuery(argv, "PrCheckRollup"),
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-snap/check-runs?per_page=100&page=1",
        reply: () => ({
          stdout: {
            check_runs: [
              {
                name: "Cursor Bugbot",
                status: "queued",
                conclusion: null,
                app: { name: "Cursor", slug: "cursor" },
              },
            ],
          },
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/actions/runs?head_sha=sha-snap&per_page=100&page=1",
        reply: () => ({ stdout: { workflow_runs: [] } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-snap/status?per_page=100",
        reply: () => ({ stdout: { state: "pending", statuses: [] } }),
      },
    ]);

    const snapshot = await readSnapshot({
      reader: new GhGitHubReader(runner),
      context,
      pendingHistory: "omit",
      allowDraft: false,
    });
    expect(snapshot.kind).toBe("open");
    if (snapshot.kind !== "open") throw new Error("expected open snapshot");
    expect(snapshot.reviewAutomationRunning).toBe(true);
    expect(snapshot.ci.kind).toBe("ci-pending");
  });

  it("derives FAILURE, PENDING, and SUCCESS head rollup states in commitRollups REST fallback", async () => {
    const cases: readonly {
      readonly label: string;
      readonly checkRuns: readonly unknown[];
      readonly workflowRuns: readonly unknown[];
      readonly statusState: string;
      readonly statuses: readonly unknown[];
      readonly expected: "FAILURE" | "PENDING" | "SUCCESS";
    }[] = [
      {
        label: "FAILURE",
        checkRuns: [
          { name: "lint", status: "completed", conclusion: "success" },
          { name: "test", status: "completed", conclusion: "failure" },
        ],
        workflowRuns: [],
        statusState: "pending",
        statuses: [],
        expected: "FAILURE",
      },
      {
        label: "PENDING",
        checkRuns: [
          { name: "lint", status: "completed", conclusion: "success" },
        ],
        workflowRuns: [
          { id: 90, name: "Deploy", status: "in_progress", conclusion: null },
        ],
        statusState: "pending",
        statuses: [],
        expected: "PENDING",
      },
      {
        label: "SUCCESS",
        checkRuns: [
          { name: "lint", status: "completed", conclusion: "success" },
        ],
        workflowRuns: [],
        statusState: "success",
        statuses: [{ context: "gate", state: "success" }],
        expected: "SUCCESS",
      },
    ];

    for (const scenario of cases) {
      const { runner } = createFakeRunner([
        {
          match: (argv) => isGraphqlQuery(argv, "PrCommitStatuses"),
          reply: () => ({
            stdout: {
              data: {
                repository: {
                  pullRequest: {
                    commits: {
                      nodes: [
                        { commit: { oid: "sha-prev", statusCheckRollup: null } },
                        { commit: { oid: "sha-head", statusCheckRollup: null } },
                      ],
                    },
                  },
                },
              },
            },
          }),
        },
        {
          match: (argv) =>
            restEndpoint(argv) === "repos/owner/repo/pulls/42/commits?per_page=100",
          reply: () => ({
            stdout: [{ sha: "sha-prev" }, { sha: "sha-head" }],
          }),
        },
        {
          match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
          reply: () => ({ stdout: { head: { sha: "sha-head" } } }),
        },
        {
          match: (argv) =>
            restEndpoint(argv) ===
            "repos/owner/repo/commits/sha-head/check-runs?per_page=100&page=1",
          reply: () => ({ stdout: { check_runs: scenario.checkRuns } }),
        },
        {
          match: (argv) =>
            restEndpoint(argv) ===
            "repos/owner/repo/actions/runs?head_sha=sha-head&per_page=100&page=1",
          reply: () => ({ stdout: { workflow_runs: scenario.workflowRuns } }),
        },
        {
          match: (argv) =>
            restEndpoint(argv) ===
            "repos/owner/repo/commits/sha-head/status?per_page=100",
          reply: () => ({
            stdout: { state: scenario.statusState, statuses: scenario.statuses },
          }),
        },
      ]);

      const rollups = await new GhGitHubReader(runner).commitRollups(context);
      expect(rollups).toEqual([
        { oid: "sha-prev", state: null },
        { oid: "sha-head", state: scenario.expected },
      ]);
    }
  });

  it("uses non-rollup GraphQL reviewThreadPage when only statusCheckRollup is blocked", async () => {
    const { runner, calls } = createFakeRunner([
      {
        match: (argv) => isGraphqlQuery(argv, "ReviewThreads"),
        reply: () => ({
          stdout: {
            data: {
              repository: {
                pullRequest: {
                  reviewThreads: {
                    pageInfo: { hasNextPage: false, endCursor: null },
                    nodes: [
                      {
                        id: "thread-1",
                        isResolved: false,
                        comments: {
                          nodes: [
                            {
                              body: "Fix this bug",
                              createdAt: "2026-01-01T00:00:00Z",
                              path: "src/app.ts",
                              line: 12,
                              author: { login: "alice" },
                            },
                          ],
                        },
                      },
                    ],
                  },
                },
              },
            },
          },
        }),
      },
    ]);

    const threads = await resolveReviewThreads(new GhGitHubReader(runner), context);
    expect(threads).toHaveLength(1);
    expect(threads[0].id).toBe("thread-1");
    expect(calls).toHaveLength(1);
  });

  it("falls back to REST review comments, reviews, and issue comments with Bugbot deduplication", async () => {
    const { runner } = createFakeRunner([
      {
        match: (argv) => isGraphqlQuery(argv, "ReviewThreads"),
        reply: () => ({
          code: 1,
          stderr: "Resource not accessible by integration",
        }),
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => ({ stdout: { head: { sha: "sha-head" } } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/pulls/42/comments?per_page=100",
        reply: () => ({
          stdout: [
            {
              id: 102,
              in_reply_to_id: 101,
              body: "Fixed in 1234abc",
              path: "src/a.ts",
              line: null,
              original_line: 10,
              position: null,
              created_at: "2026-01-01T00:02:00Z",
              user: { login: "dev" },
            },
            {
              id: 101,
              in_reply_to_id: null,
              body: "Possible null deref\nRUN_ID: run-1",
              path: "src/a.ts",
              line: null,
              original_line: 10,
              position: null,
              created_at: "2026-01-01T00:01:00Z",
              user: { login: "cursor[bot]" },
            },
            {
              id: 103,
              in_reply_to_id: null,
              body: "Outdated without resolution marker",
              path: "src/b.ts",
              line: null,
              original_line: 20,
              position: null,
              created_at: "2026-01-01T00:03:00Z",
              user: { login: "bob" },
            },
          ],
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/pulls/42/reviews?per_page=100",
        reply: () => ({
          stdout: [
            {
              id: 201,
              state: "CHANGES_REQUESTED",
              body: "Please handle errors",
              commit_id: "sha-head",
              submitted_at: "2026-01-01T00:04:00Z",
              user: { login: "reviewer" },
            },
            {
              id: 202,
              state: "CHANGES_REQUESTED",
              body: "Stale review on old commit",
              commit_id: "sha-old",
              submitted_at: "2026-01-01T00:00:30Z",
              user: { login: "reviewer" },
            },
          ],
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/issues/42/comments?per_page=100",
        reply: () => ({
          stdout: [
            {
              id: 301,
              body: "Bugbot summary for inline run\nRUN_ID: run-1",
              created_at: "2026-01-01T00:05:00Z",
              user: { login: "cursor[bot]" },
            },
            {
              id: 302,
              body: "Agentic Security Review finding\nCURSOR_AUTOMATION_ID: run-2",
              created_at: "2026-01-01T00:06:00Z",
              user: { login: "cursor" },
            },
            {
              id: 303,
              body: "LGTM from teammate",
              created_at: "2026-01-01T00:07:00Z",
              user: { login: "carol" },
            },
            {
              id: 304,
              body: "## PR Summary\n\n<!-- CURSOR_SUMMARY -->\nReviewed by Cursor Bugbot",
              created_at: "2026-01-01T00:08:00Z",
              user: { login: "cursor[bot]" },
            },
          ],
        }),
      },
    ]);

    const threads = await resolveReviewThreads(new GhGitHubReader(runner), context);
    expect(threads).toEqual([
      {
        id: "rest-thread:101",
        firstComment: {
          authorLogin: "cursor[bot]",
          body: "Possible null deref\nRUN_ID: run-1",
          path: "src/a.ts",
          line: 10,
          createdAt: "2026-01-01T00:01:00Z",
        },
        isBugbot: true,
        bugbotReviewPasses: 2,
      },
      {
        id: "rest-thread:103",
        firstComment: {
          authorLogin: "bob",
          body: "Outdated without resolution marker",
          path: "src/b.ts",
          line: 20,
          createdAt: "2026-01-01T00:03:00Z",
        },
        isBugbot: false,
        bugbotReviewPasses: 2,
      },
      {
        id: "rest-review:201",
        firstComment: {
          authorLogin: "reviewer",
          body: "Please handle errors",
          path: null,
          line: null,
          createdAt: "2026-01-01T00:04:00Z",
        },
        isBugbot: false,
        bugbotReviewPasses: 2,
      },
      {
        id: "rest-issue-comment:302",
        firstComment: {
          authorLogin: "cursor",
          body: "Agentic Security Review finding\nCURSOR_AUTOMATION_ID: run-2",
          path: null,
          line: null,
          createdAt: "2026-01-01T00:06:00Z",
        },
        isBugbot: true,
        bugbotReviewPasses: 2,
      },
    ]);
  });
});

describe("Bugbot REST fallback fixes", () => {
  it("deduplicates workflow runs across pages and drops superseded cancelled/stale runs", async () => {
    const page1CheckRuns = Array.from({ length: 100 }, (_, index) => ({
      id: index + 1,
      name: `check-${index + 1}`,
      status: "completed",
      conclusion: "success",
      html_url: `https://github.com/owner/repo/runs/${index + 1}`,
    }));
    const page1WorkflowRuns = [
      {
        id: 500,
        workflow_id: 10,
        name: "CI",
        run_number: 1,
        run_attempt: 1,
        status: "completed",
        conclusion: "cancelled",
        html_url: "https://github.com/owner/repo/actions/runs/500",
        check_suite_id: 2000,
      },
      {
        id: 501,
        workflow_id: 10,
        name: "CI",
        run_number: 2,
        run_attempt: 1,
        status: "completed",
        conclusion: "stale",
        html_url: "https://github.com/owner/repo/actions/runs/501",
        check_suite_id: 2001,
      },
      {
        id: 600,
        workflow_id: 20,
        name: "Lint",
        run_number: 1,
        run_attempt: 1,
        status: "completed",
        conclusion: "cancelled",
        html_url: "https://github.com/owner/repo/actions/runs/600",
        check_suite_id: 3000,
      },
      ...Array.from({ length: 97 }, (_, index) => ({
        id: 1000 + index,
        workflow_id: 10,
        name: "CI",
        run_number: index + 3,
        run_attempt: 1,
        status: "completed",
        conclusion: "cancelled",
        html_url: `https://github.com/owner/repo/actions/runs/${1000 + index}`,
        check_suite_id: 5000 + index,
      })),
    ];

    const { runner } = createFakeRunner([
      {
        match: (argv) => argv[0] === "gh" && argv[1] === "pr" && argv[2] === "checks",
        reply: () => ({ code: 1, stderr: "Resource not accessible by integration" }),
      },
      {
        match: (argv) => isGraphqlQuery(argv, "PrCheckRollup"),
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => isGraphqlQuery(argv, "PrCommitStatuses"),
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => ({ stdout: { head: { sha: "sha-bug1" } } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) === "repos/owner/repo/pulls/42/commits?per_page=100",
        reply: () => ({ stdout: [{ sha: "sha-bug1" }] }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-bug1/check-runs?per_page=100&page=1",
        reply: () => ({ stdout: { check_runs: page1CheckRuns } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-bug1/check-runs?per_page=100&page=2",
        reply: () => ({
          stdout: {
            check_runs: [
              {
                id: 101,
                name: "test (3.12)",
                status: "completed",
                conclusion: "success",
                details_url: "https://github.com/owner/repo/actions/runs/502/job/10",
                html_url: "https://github.com/owner/repo/actions/runs/502/job/10",
                app: { name: "GitHub Actions", slug: "github-actions" },
                check_suite: { id: 2002 },
              },
              {
                id: 102,
                name: "Lint",
                status: "completed",
                conclusion: "success",
                html_url: "https://github.com/owner/repo/runs/102",
                check_suite: { id: 3000 },
              },
            ],
          },
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/actions/runs?head_sha=sha-bug1&per_page=100&page=1",
        reply: () => ({ stdout: { workflow_runs: page1WorkflowRuns } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/actions/runs?head_sha=sha-bug1&per_page=100&page=2",
        reply: () => ({
          stdout: {
            workflow_runs: [
              {
                id: 502,
                workflow_id: 10,
                name: "CI",
                run_number: 100,
                run_attempt: 1,
                status: "completed",
                conclusion: "success",
                html_url: "https://github.com/owner/repo/actions/runs/502",
                check_suite_id: 2002,
              },
              {
                id: 700,
                workflow_id: 30,
                name: "Deploy",
                run_number: 1,
                run_attempt: 1,
                status: "completed",
                conclusion: "cancelled",
                html_url: "https://github.com/owner/repo/actions/runs/700",
                check_suite_id: 4001,
              },
              {
                id: 700,
                workflow_id: 30,
                name: "Deploy",
                run_number: 1,
                run_attempt: 2,
                status: "completed",
                conclusion: "success",
                html_url: "https://github.com/owner/repo/actions/runs/700",
                check_suite_id: 4001,
              },
            ],
          },
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-bug1/status?per_page=100",
        reply: () => ({ stdout: { state: "pending", statuses: [] } }),
      },
    ]);

    const reader = new GhGitHubReader(runner);
    const page = await reader.checkRollupPage(context, null);
    expect(page.endCursor).toBeNull();
    expect(page.checks.some((check) => check.kind === "failed")).toBe(false);
    expect(page.checks.filter((check) => check.name === "CI")).toHaveLength(0);
    expect(page.checks.filter((check) => check.name === "Lint")).toHaveLength(1);
    expect(page.checks.filter((check) => check.name === "Deploy")).toEqual([
      {
        name: "Deploy",
        description: "",
        link: "https://github.com/owner/repo/actions/runs/700",
        workflow: "Deploy",
        kind: "passed",
        reportedState: "SUCCESS",
      },
    ]);
    expect(await reader.commitRollups(context)).toEqual([
      { oid: "sha-bug1", state: "SUCCESS" },
    ]);
  });

  it("keeps outdated and file-level REST inline review threads unresolved (fail closed)", async () => {
    const { runner } = createFakeRunner([
      {
        match: (argv) => isGraphqlQuery(argv, "ReviewThreads"),
        reply: () => ({ code: 1, stderr: "Resource not accessible by integration" }),
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => ({ stdout: { head: { sha: "sha-bug2" } } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/pulls/42/comments?per_page=100",
        reply: () => ({
          stdout: [
            {
              id: 11,
              in_reply_to_id: null,
              body: "Fix race condition",
              path: "src/a.ts",
              line: null,
              original_line: 15,
              position: null,
              created_at: "2026-01-01T00:01:00Z",
              user: { login: "alice" },
            },
            {
              id: 12,
              in_reply_to_id: 11,
              body: "Looks done\ndone",
              path: "src/a.ts",
              line: null,
              original_line: 15,
              position: null,
              created_at: "2026-01-01T00:02:00Z",
              user: { login: "dev" },
            },
            {
              id: 13,
              in_reply_to_id: null,
              body: "File-level concern\nChecklist:\n[x] checked locally\nfixed",
              path: "src/file.ts",
              line: null,
              original_line: null,
              position: null,
              created_at: "2026-01-01T00:03:00Z",
              user: { login: "bob" },
            },
          ],
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/pulls/42/reviews?per_page=100",
        reply: () => ({ stdout: [] }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/issues/42/comments?per_page=100",
        reply: () => ({ stdout: [] }),
      },
    ]);

    const threads = await resolveReviewThreads(new GhGitHubReader(runner), context);
    expect(threads.map((thread) => thread.id)).toEqual([
      "rest-thread:11",
      "rest-thread:13",
    ]);
  });

  it("ignores non-Bugbot security discussions, tracks latest decisive review state, and skips clean Bugbot summaries", async () => {
    const { runner } = createFakeRunner([
      {
        match: (argv) => isGraphqlQuery(argv, "ReviewThreads"),
        reply: () => ({ code: 1, stderr: "Resource not accessible by integration" }),
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => ({ stdout: { head: { sha: "sha-bug3" } } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/pulls/42/comments?per_page=100",
        reply: () => ({ stdout: [] }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/pulls/42/reviews?per_page=100",
        reply: () => ({
          stdout: [
            {
              id: 201,
              state: "CHANGES_REQUESTED",
              body: "Fix issue",
              commit_id: "sha-bug3",
              submitted_at: "2026-01-01T00:01:00Z",
              user: { login: "alice" },
            },
            {
              id: 202,
              state: "APPROVED",
              body: "LGTM now",
              commit_id: "sha-bug3",
              submitted_at: "2026-01-01T00:02:00Z",
              user: { login: "alice" },
            },
            {
              id: 203,
              state: "CHANGES_REQUESTED",
              body: "Old block",
              commit_id: "sha-bug3",
              submitted_at: "2026-01-01T00:01:00Z",
              user: { login: "bob" },
            },
            {
              id: 204,
              state: "DISMISSED",
              body: "Dismissed",
              commit_id: "sha-bug3",
              submitted_at: "2026-01-01T00:02:00Z",
              user: { login: "bob" },
            },
            {
              id: 205,
              state: "CHANGES_REQUESTED",
              body: "Still needs fix",
              commit_id: "sha-bug3",
              submitted_at: "2026-01-01T00:01:00Z",
              user: { login: "carol" },
            },
            {
              id: 206,
              state: "COMMENTED",
              body: "Following up on thread",
              commit_id: "sha-bug3",
              submitted_at: "2026-01-01T00:02:00Z",
              user: { login: "carol" },
            },
            {
              id: 207,
              state: "COMMENTED",
              body: "Security note from human reviewer",
              commit_id: "sha-bug3",
              submitted_at: "2026-01-01T00:03:00Z",
              user: { login: "security-lead" },
            },
            {
              id: 208,
              state: "COMMENTED",
              body: "Cursor Bugbot reviewed your changes and found 0 issues.",
              commit_id: "sha-bug3",
              submitted_at: "2026-01-01T00:04:00Z",
              user: { login: "cursor[bot]" },
            },
          ],
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/issues/42/comments?per_page=100",
        reply: () => ({
          stdout: [
            {
              id: 301,
              body: "Reviewed the security implications and looks good.",
              created_at: "2026-01-01T00:05:00Z",
              user: { login: "security-engineer" },
            },
            {
              id: 302,
              body: "Automated security review dependency notice.",
              created_at: "2026-01-01T00:06:00Z",
              user: { login: "dependabot[bot]" },
            },
            {
              id: 303,
              body: "Cursor Bugbot found no potential issues.",
              created_at: "2026-01-01T00:07:00Z",
              user: { login: "cursor[bot]" },
            },
          ],
        }),
      },
    ]);

    const threads = await resolveReviewThreads(new GhGitHubReader(runner), context);
    expect(threads.map((thread) => thread.id)).toEqual(["rest-review:205"]);
  });

  it("skips non-blocking Bugbot summary reviews when inline threads exist", async () => {
    const { runner } = createFakeRunner([
      {
        match: (argv) => isGraphqlQuery(argv, "ReviewThreads"),
        reply: () => ({ code: 1, stderr: "Resource not accessible by integration" }),
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => ({ stdout: { head: { sha: "sha-summary" } } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/pulls/42/comments?per_page=100",
        reply: () => ({
          stdout: [
            {
              id: 501,
              pull_request_review_id: 901,
              in_reply_to_id: null,
              body: "Bug here\nRUN_ID: run-inline",
              path: "src/a.ts",
              line: 10,
              original_line: 10,
              position: 1,
              created_at: "2026-01-01T00:01:00Z",
              user: { login: "cursor[bot]" },
            },
          ],
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/pulls/42/reviews?per_page=100",
        reply: () => ({
          stdout: [
            {
              id: 901,
              state: "COMMENTED",
              body: "Cursor Bugbot reviewed your changes and left 1 inline comment.",
              commit_id: "sha-summary",
              submitted_at: "2026-01-01T00:01:05Z",
              user: { login: "cursor[bot]" },
            },
            {
              id: 902,
              state: "COMMENTED",
              body: "Cursor Bugbot has reviewed this commit.",
              commit_id: "sha-summary",
              submitted_at: "2026-01-01T00:02:00Z",
              user: { login: "cursor[bot]" },
            },
          ],
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/issues/42/comments?per_page=100",
        reply: () => ({ stdout: [] }),
      },
    ]);

    const threads = await resolveReviewThreads(new GhGitHubReader(runner), context);
    expect(threads.map((thread) => thread.id)).toEqual(["rest-thread:501"]);
  });

  it("throws retryable WatcherQueryError on mid-pagination GraphQL errors instead of mixing REST", async () => {
    const { runner, calls } = createFakeRunner([
      {
        match: (argv) => argv[0] === "gh" && argv[1] === "pr" && argv[2] === "checks",
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) =>
          isGraphqlQuery(argv, "PrCheckRollup") &&
          !argv.some((arg) => arg.startsWith("after=")),
        reply: () => ({
          stdout: {
            data: {
              repository: {
                pullRequest: {
                  commits: {
                    nodes: [
                      {
                        commit: {
                          statusCheckRollup: {
                            contexts: {
                              pageInfo: { hasNextPage: true, endCursor: "gql-c1" },
                              nodes: [
                                {
                                  __typename: "CheckRun",
                                  name: "page1-check",
                                  status: "COMPLETED",
                                  conclusion: "SUCCESS",
                                },
                              ],
                            },
                          },
                        },
                      },
                    ],
                  },
                },
              },
            },
          },
        }),
      },
      {
        match: (argv) =>
          isGraphqlQuery(argv, "PrCheckRollup") &&
          argv.includes("after=gql-c1"),
        reply: () => ({
          stdout: {
            errors: [{ message: "Internal GraphQL error on page 2" }],
            data: null,
          },
        }),
      },
      {
        match: (argv) =>
          isGraphqlQuery(argv, "ReviewThreads") &&
          !argv.some((arg) => arg.startsWith("after=")),
        reply: () => ({
          stdout: {
            data: {
              repository: {
                pullRequest: {
                  reviewThreads: {
                    pageInfo: { hasNextPage: true, endCursor: "gql-t1" },
                    nodes: [],
                  },
                },
              },
            },
          },
        }),
      },
      {
        match: (argv) =>
          isGraphqlQuery(argv, "ReviewThreads") &&
          argv.includes("after=gql-t1"),
        reply: () => ({
          stdout: {
            errors: [{ message: "Internal GraphQL error on page 2" }],
            data: null,
          },
        }),
      },
    ]);

    const reader = new GhGitHubReader(runner);
    await expect(resolveChecks(reader, context)).rejects.toMatchObject({
      failure: { retryable: true },
    });
    await expect(resolveReviewThreads(reader, context)).rejects.toMatchObject({
      failure: { retryable: true },
    });
    expect(calls.some((call) => call.includes("check-runs"))).toBe(false);
    expect(calls.some((call) => call.includes("pulls/42/comments"))).toBe(false);
  });

  it("paginates commit statuses, reviews, comments, and factors combined status state into aggregateRollupState", async () => {
    const page1Statuses = Array.from({ length: 100 }, (_, index) => ({
      context: `status-${index + 1}`,
      state: "success",
    }));
    const page1Comments = Array.from({ length: 100 }, (_, index) => ({
      id: index + 1,
      in_reply_to_id: null,
      body: `comment-${index + 1}`,
      path: "src/a.ts",
      line: index + 1,
      original_line: index + 1,
      position: 1,
      created_at: "2026-01-01T00:00:00Z",
      user: { login: "alice" },
    }));
    const page1Reviews = Array.from({ length: 100 }, (_, index) => ({
      id: 1000 + index,
      state: "COMMENTED",
      body: "note",
      commit_id: "sha-bug5",
      submitted_at: "2026-01-01T00:00:00Z",
      user: { login: `commenter-${index}` },
    }));
    const page1IssueComments = Array.from({ length: 100 }, (_, index) => ({
      id: 2000 + index,
      body: "discussion",
      created_at: "2026-01-01T00:00:00Z",
      user: { login: `human-${index}` },
    }));

    const { runner } = createFakeRunner([
      {
        match: (argv) => argv[0] === "gh" && argv[1] === "pr" && argv[2] === "checks",
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => isGraphqlQuery(argv, "PrCheckRollup"),
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => isGraphqlQuery(argv, "PrCommitStatuses"),
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => isGraphqlQuery(argv, "ReviewThreads"),
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => ({ stdout: { head: { sha: "sha-bug5" } } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) === "repos/owner/repo/pulls/42/commits?per_page=100",
        reply: () => ({ stdout: [{ sha: "sha-bug5" }] }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-bug5/check-runs?per_page=100&page=1",
        reply: () => ({ stdout: { check_runs: [] } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/actions/runs?head_sha=sha-bug5&per_page=100&page=1",
        reply: () => ({ stdout: { workflow_runs: [] } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-bug5/status?per_page=100",
        reply: () => ({ stdout: { state: "failure", statuses: page1Statuses } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-bug5/status?per_page=100&page=2",
        reply: () => ({
          stdout: {
            state: "failure",
            statuses: [{ context: "ci/page-2", state: "failure" }],
          },
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/pulls/42/comments?per_page=100",
        reply: () => ({ stdout: page1Comments }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/pulls/42/comments?per_page=100&page=2",
        reply: () => ({
          stdout: [
            {
              id: 101,
              in_reply_to_id: null,
              body: "late inline comment",
              path: "src/b.ts",
              line: 5,
              original_line: 5,
              position: 1,
              created_at: "2026-01-01T00:01:00Z",
              user: { login: "bob" },
            },
          ],
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/pulls/42/reviews?per_page=100",
        reply: () => ({ stdout: page1Reviews }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/pulls/42/reviews?per_page=100&page=2",
        reply: () => ({
          stdout: [
            {
              id: 1101,
              state: "CHANGES_REQUESTED",
              body: "late review block",
              commit_id: "sha-bug5",
              submitted_at: "2026-01-01T00:02:00Z",
              user: { login: "reviewer-101" },
            },
          ],
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/issues/42/comments?per_page=100",
        reply: () => ({ stdout: page1IssueComments }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/issues/42/comments?per_page=100&page=2",
        reply: () => ({
          stdout: [
            {
              id: 2101,
              body: "Late Bugbot finding\nCURSOR_AUTOMATION_ID: run-101",
              created_at: "2026-01-01T00:03:00Z",
              user: { login: "cursor[bot]" },
            },
          ],
        }),
      },
    ]);

    const reader = new GhGitHubReader(runner);
    const checks = await resolveChecks(reader, context);
    expect(checks.checks.some((check) => check.name === "ci/page-2" && check.kind === "failed")).toBe(true);
    expect(await reader.commitRollups(context)).toEqual([
      { oid: "sha-bug5", state: "FAILURE" },
    ]);

    const threads = await resolveReviewThreads(reader, context);
    expect(threads).toHaveLength(103);
    expect(threads.some((thread) => thread.id === "rest-thread:101")).toBe(true);
    expect(threads.some((thread) => thread.id === "rest-review:1101")).toBe(true);
    expect(threads.some((thread) => thread.id === "rest-issue-comment:2101")).toBe(true);
  });

  it("factors top-level combined status state into commitRollups even when page 1 statuses are passing", async () => {
    const { runner } = createFakeRunner([
      {
        match: (argv) => isGraphqlQuery(argv, "PrCommitStatuses"),
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => ({ stdout: { head: { sha: "sha-combined" } } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) === "repos/owner/repo/pulls/42/commits?per_page=100",
        reply: () => ({ stdout: [{ sha: "sha-combined" }] }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-combined/check-runs?per_page=100&page=1",
        reply: () => ({
          stdout: {
            check_runs: [
              { name: "lint", status: "completed", conclusion: "success" },
            ],
          },
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/actions/runs?head_sha=sha-combined&per_page=100&page=1",
        reply: () => ({ stdout: { workflow_runs: [] } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-combined/status?per_page=100",
        reply: () => ({
          stdout: {
            state: "error",
            statuses: [{ context: "ci/one", state: "success" }],
          },
        }),
      },
    ]);

    expect(await new GhGitHubReader(runner).commitRollups(context)).toEqual([
      { oid: "sha-combined", state: "ERROR" },
    ]);
  });

  it("groups workflow runs by path or name when workflow_id is omitted and uses id tie-breaking", async () => {
    const { runner } = createFakeRunner([
      {
        match: (argv) => isGraphqlQuery(argv, "PrCheckRollup"),
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => ({ stdout: { head: { sha: "sha-key" } } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-key/check-runs?per_page=100&page=1",
        reply: () => ({ stdout: { check_runs: [] } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/actions/runs?head_sha=sha-key&per_page=100&page=1",
        reply: () => ({
          stdout: {
            workflow_runs: [
              {
                id: 10,
                path: ".github/workflows/release.yml",
                name: "Release",
                status: "completed",
                conclusion: "cancelled",
                html_url: "https://github.com/owner/repo/actions/runs/10",
              },
              {
                id: 11,
                path: ".github/workflows/release.yml",
                name: "Release",
                status: "completed",
                conclusion: "success",
                html_url: "https://github.com/owner/repo/actions/runs/11",
              },
              {
                id: 20,
                name: "Smoke",
                status: "completed",
                conclusion: "stale",
                html_url: "https://github.com/owner/repo/actions/runs/20",
              },
              {
                id: 21,
                name: "Smoke",
                status: "completed",
                conclusion: "success",
                html_url: "https://github.com/owner/repo/actions/runs/21",
              },
            ],
          },
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-key/status?per_page=100",
        reply: () => ({ stdout: { state: "pending", statuses: [] } }),
      },
    ]);

    const page = await new GhGitHubReader(runner).checkRollupPage(context, null);
    expect(page.checks.map((check) => [check.name, check.kind])).toEqual([
      ["Release", "passed"],
      ["Smoke", "passed"],
    ]);
  });

  it("throws retryable WatcherQueryError when mid-pagination GraphQL returns 403 or null statusCheckRollup", async () => {
    const { runner, calls } = createFakeRunner([
      {
        match: (argv) =>
          isGraphqlQuery(argv, "PrCheckRollup") &&
          argv.includes("after=cursor-null"),
        reply: () => ({
          stdout: {
            data: {
              repository: {
                pullRequest: {
                  commits: { nodes: [{ commit: { statusCheckRollup: null } }] },
                },
              },
            },
          },
        }),
      },
      {
        match: (argv) =>
          isGraphqlQuery(argv, "ReviewThreads") &&
          argv.includes("after=cursor-403"),
        reply: () => ({
          code: 1,
          stderr: "Resource not accessible by integration (HTTP 403)",
        }),
      },
    ]);

    const reader = new GhGitHubReader(runner);
    await expect(
      reader.checkRollupPage(context, "cursor-null")
    ).rejects.toMatchObject({ failure: { retryable: true } });
    await expect(
      reader.reviewThreadPage(context, "cursor-403")
    ).rejects.toMatchObject({ failure: { retryable: true } });
    expect(calls.some((call) => call.includes("pulls/42"))).toBe(false);
  });

  it("covers workflow runs strictly by check_suite.id or bounded actions run URL without prefix collisions", async () => {
    const { runner } = createFakeRunner([
      {
        match: (argv) => isGraphqlQuery(argv, "PrCheckRollup"),
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => ({ stdout: { head: { sha: "sha-identity" } } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-identity/check-runs?per_page=100&page=1",
        reply: () => ({
          stdout: {
            check_runs: [
              {
                id: 1,
                name: "job-by-suite",
                status: "completed",
                conclusion: "success",
                html_url: "https://github.com/owner/repo/runs/1",
                check_suite: { id: 720 },
              },
              {
                id: 2,
                name: "job-by-details-url",
                status: "completed",
                conclusion: "success",
                details_url: "https://github.com/owner/repo/actions/runs/121/job/9",
                html_url: "https://github.com/owner/repo/runs/2",
              },
              {
                id: 3,
                name: "job-by-html-url-query",
                status: "completed",
                conclusion: "success",
                html_url: "https://github.com/owner/repo/actions/runs/123?attempt=1",
              },
              {
                id: 4,
                name: "job-by-non-boundary-suffix",
                status: "completed",
                conclusion: "success",
                details_url: "https://github.com/owner/repo/actions/runs/12x",
                html_url: "https://github.com/owner/repo/runs/4",
              },
              {
                id: 5,
                name: "job-by-exact-url-end",
                status: "completed",
                conclusion: "success",
                details_url: "https://github.com/owner/repo/actions/runs/124",
                html_url: "https://github.com/owner/repo/runs/5",
              },
            ],
          },
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/actions/runs?head_sha=sha-identity&per_page=100&page=1",
        reply: () => ({
          stdout: {
            workflow_runs: [
              {
                id: 120,
                workflow_id: 1,
                name: "SuiteCovered",
                status: "completed",
                conclusion: "success",
                html_url: "https://github.com/owner/repo/actions/runs/120",
                check_suite_id: 720,
              },
              {
                id: 121,
                workflow_id: 2,
                name: "DetailsUrlCovered",
                status: "completed",
                conclusion: "success",
                html_url: "https://github.com/owner/repo/actions/runs/121",
                check_suite_id: 721,
              },
              {
                id: 123,
                workflow_id: 3,
                name: "QueryUrlCovered",
                status: "completed",
                conclusion: "success",
                html_url: "https://github.com/owner/repo/actions/runs/123",
                check_suite_id: 723,
              },
              {
                id: 124,
                workflow_id: 5,
                name: "EndUrlCovered",
                status: "completed",
                conclusion: "success",
                html_url: "https://github.com/owner/repo/actions/runs/124",
                check_suite_id: 724,
              },
              {
                id: 12,
                workflow_id: 4,
                name: "PrefixMustNotMatch",
                status: "queued",
                conclusion: null,
                html_url: "https://github.com/owner/repo/actions/runs/12",
                check_suite_id: 712,
              },
            ],
          },
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-identity/status?per_page=100",
        reply: () => ({ stdout: { state: "success", statuses: [] } }),
      },
    ]);

    const page = await new GhGitHubReader(runner).checkRollupPage(context, null);
    expect(page.checks.map((check) => [check.name, check.kind])).toEqual([
      ["job-by-suite", "passed"],
      ["job-by-details-url", "passed"],
      ["job-by-html-url-query", "passed"],
      ["job-by-non-boundary-suffix", "passed"],
      ["job-by-exact-url-end", "passed"],
      ["PrefixMustNotMatch", "pending"],
    ]);
  });

  it("does not hide a queued rerun or separate failing workflow sharing a workflow name with a passing check-run", async () => {
    const { runner } = createFakeRunner([
      {
        match: (argv) => argv[0] === "gh" && argv[1] === "pr" && argv[2] === "checks",
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => isGraphqlQuery(argv, "PrCheckRollup"),
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => isGraphqlQuery(argv, "PrCommitStatuses"),
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => ({ stdout: { head: { sha: "sha-rerun" } } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) === "repos/owner/repo/pulls/42/commits?per_page=100",
        reply: () => ({ stdout: [{ sha: "sha-rerun" }] }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-rerun/check-runs?per_page=100&page=1",
        reply: () => ({
          stdout: {
            check_runs: [
              {
                id: 50,
                name: "CI / lint",
                workflow: "CI",
                status: "completed",
                conclusion: "success",
                details_url: "https://github.com/owner/repo/actions/runs/100/job/1",
                html_url: "https://github.com/owner/repo/actions/runs/100/job/1",
                app: { name: "CI", slug: "custom-ci" },
                check_suite: { id: 800 },
              },
            ],
          },
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/actions/runs?head_sha=sha-rerun&per_page=100&page=1",
        reply: () => ({
          stdout: {
            workflow_runs: [
              {
                id: 200,
                workflow_id: 10,
                name: "CI",
                run_number: 2,
                run_attempt: 1,
                status: "queued",
                conclusion: null,
                html_url: "https://github.com/owner/repo/actions/runs/200",
                check_suite_id: 900,
              },
              {
                id: 300,
                workflow_id: 20,
                name: "CI",
                run_number: 1,
                run_attempt: 1,
                status: "completed",
                conclusion: "failure",
                html_url: "https://github.com/owner/repo/actions/runs/300",
                check_suite_id: 950,
              },
            ],
          },
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-rerun/status?per_page=100",
        reply: () => ({ stdout: { state: "pending", statuses: [] } }),
      },
    ]);

    const reader = new GhGitHubReader(runner);
    const resolved = await resolveChecks(reader, context);
    expect(resolved.checks).toEqual([
      {
        name: "CI / lint",
        description: "",
        link: "https://github.com/owner/repo/actions/runs/100/job/1",
        workflow: "CI",
        kind: "passed",
        reportedState: "SUCCESS",
      },
      {
        name: "CI",
        description: "",
        link: "https://github.com/owner/repo/actions/runs/200",
        workflow: "CI",
        kind: "pending",
        reportedState: "PENDING",
      },
      {
        name: "CI",
        description: "",
        link: "https://github.com/owner/repo/actions/runs/300",
        workflow: "CI",
        kind: "failed",
        reportedState: "FAILURE",
      },
    ]);
    expect(await reader.commitRollups(context)).toEqual([
      { oid: "sha-rerun", state: "FAILURE" },
    ]);
  });

  it("keeps a queued rerun pending when an older check-run shares its workflow name", async () => {
    const { runner } = createFakeRunner([
      {
        match: (argv) => argv[0] === "gh" && argv[1] === "pr" && argv[2] === "checks",
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => isGraphqlQuery(argv, "PrCheckRollup"),
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => isGraphqlQuery(argv, "PrCommitStatuses"),
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => ({ stdout: { head: { sha: "sha-queued" } } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) === "repos/owner/repo/pulls/42/commits?per_page=100",
        reply: () => ({ stdout: [{ sha: "sha-queued" }] }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-queued/check-runs?per_page=100&page=1",
        reply: () => ({
          stdout: {
            check_runs: [
              {
                id: 51,
                name: "CI",
                workflow: "CI",
                status: "completed",
                conclusion: "success",
                details_url: "https://github.com/owner/repo/actions/runs/100/job/1",
                html_url: "https://github.com/owner/repo/actions/runs/100/job/1",
                app: { name: "GitHub Actions", slug: "github-actions" },
                check_suite: { id: 800 },
              },
            ],
          },
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/actions/runs?head_sha=sha-queued&per_page=100&page=1",
        reply: () => ({
          stdout: {
            workflow_runs: [
              {
                id: 200,
                workflow_id: 10,
                name: "CI",
                run_number: 2,
                run_attempt: 1,
                status: "queued",
                conclusion: null,
                html_url: "https://github.com/owner/repo/actions/runs/200",
                check_suite_id: 900,
              },
            ],
          },
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-queued/status?per_page=100",
        reply: () => ({ stdout: { state: "pending", statuses: [] } }),
      },
    ]);

    const reader = new GhGitHubReader(runner);
    const resolved = await resolveChecks(reader, context);
    expect(resolved.checks).toEqual([
      {
        name: "CI",
        description: "",
        link: "https://github.com/owner/repo/actions/runs/100/job/1",
        workflow: "GitHub Actions",
        kind: "passed",
        reportedState: "SUCCESS",
      },
      {
        name: "CI",
        description: "",
        link: "https://github.com/owner/repo/actions/runs/200",
        workflow: "CI",
        kind: "pending",
        reportedState: "PENDING",
      },
    ]);
    expect(await reader.commitRollups(context)).toEqual([
      { oid: "sha-queued", state: "PENDING" },
    ]);
  });

  it("keeps Bugbot reviews containing clean phrases alongside DESCRIPTION START and keeps marker-less issue findings", async () => {
    const { runner } = createFakeRunner([
      {
        match: (argv) => isGraphqlQuery(argv, "ReviewThreads"),
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => ({ stdout: { head: { sha: "sha-findings" } } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/pulls/42/comments?per_page=100",
        reply: () => ({
          stdout: [
            {
              id: 701,
              in_reply_to_id: null,
              commit_id: "sha-findings",
              body: "Inline Bugbot issue\nRUN_ID: run-inline-1",
              path: "src/a.ts",
              line: 5,
              original_line: 5,
              created_at: "2026-01-01T00:01:00Z",
              user: { login: "cursor[bot]" },
            },
          ],
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/pulls/42/reviews?per_page=100",
        reply: () => ({
          stdout: [
            {
              id: 801,
              state: "COMMENTED",
              commit_id: "sha-findings",
              submitted_at: "2026-01-01T00:02:00Z",
              user: { login: "cursor[bot]" },
              body: "Cursor Bugbot found no issues in module A.\n\n<!-- DESCRIPTION START -->\nNull deref in module B\n<!-- DESCRIPTION END -->",
            },
          ],
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/issues/42/comments?per_page=100",
        reply: () => ({
          stdout: [
            {
              id: 901,
              created_at: "2026-01-01T00:03:00Z",
              user: { login: "cursor[bot]" },
              body: "Bugbot detected an unguarded null dereference in src/b.ts",
            },
            {
              id: 902,
              created_at: "2026-01-01T00:04:00Z",
              user: { login: "cursor[bot]" },
              body: "0 issues found in module A.\n\n<!-- DESCRIPTION START -->\nRace condition in module C\n<!-- DESCRIPTION END -->",
            },
          ],
        }),
      },
    ]);

    const threads = await resolveReviewThreads(new GhGitHubReader(runner), context);
    expect(threads.map((thread) => thread.id)).toEqual([
      "rest-thread:701",
      "rest-review:801",
      "rest-issue-comment:901",
      "rest-issue-comment:902",
    ]);
  });

  it("suppresses BUGBOT_REVIEW summary headers only when covered by inline commit threads or zero-issue wording", async () => {
    const coveredRunner = createFakeRunner([
      {
        match: (argv) => isGraphqlQuery(argv, "ReviewThreads"),
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => ({ stdout: { head: { sha: "sha-covered" } } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/pulls/42/comments?per_page=100",
        reply: () => ({
          stdout: [
            {
              id: 711,
              in_reply_to_id: null,
              commit_id: "sha-covered",
              body: "Inline bug\nRUN_ID: run-covered",
              path: "src/a.ts",
              line: 10,
              original_line: 10,
              created_at: "2026-01-01T00:01:00Z",
              user: { login: "cursor[bot]" },
            },
          ],
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/pulls/42/reviews?per_page=100",
        reply: () => ({
          stdout: [
            {
              id: 811,
              state: "COMMENTED",
              commit_id: "sha-covered",
              submitted_at: "2026-01-01T00:02:00Z",
              user: { login: "cursor[bot]" },
              body: "<!-- BUGBOT_REVIEW -->\nCursor Bugbot has reviewed your changes using high effort and found 2 potential issues.\n\n<!-- BUGBOT_FIX_ALL -->\n<a href=\"https://cursor.com\">Fix All</a>\n<!-- /BUGBOT_FIX_ALL -->\n\n<sup>Reviewed by [Cursor Bugbot](https://cursor.com/bugbot) for commit sha-covered.</sup>",
            },
            {
              id: 812,
              state: "COMMENTED",
              commit_id: "sha-covered",
              submitted_at: "2026-01-01T00:03:00Z",
              user: { login: "cursor[bot]" },
              body: "<!-- BUGBOT_REVIEW -->\nCursor Bugbot has reviewed your changes and found 1 potential issue.\n\nMissing null check in src/b.ts.",
            },
            {
              id: 813,
              state: "COMMENTED",
              commit_id: "sha-covered",
              submitted_at: "2026-01-01T00:04:00Z",
              user: { login: "cursor[bot]" },
              body: "<!-- BUGBOT_REVIEW -->\nCursor Bugbot has reviewed your changes and found 0 potential issues.",
            },
          ],
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/issues/42/comments?per_page=100",
        reply: () => ({
          stdout: [
            {
              id: 911,
              created_at: "2026-01-01T00:05:00Z",
              user: { login: "cursor[bot]" },
              body: "Cursor Bugbot reported zero issues.",
            },
            {
              id: 912,
              created_at: "2026-01-01T00:06:00Z",
              user: { login: "cursor[bot]" },
              body: "## PR Summary\n\n<!-- CURSOR_SUMMARY -->\nTightens severity filters when Bugbot found 1 potential issue.\n<!-- /CURSOR_SUMMARY -->",
            },
          ],
        }),
      },
    ]);

    const coveredThreads = await resolveReviewThreads(
      new GhGitHubReader(coveredRunner.runner),
      context
    );
    expect(coveredThreads.map((thread) => thread.id)).toEqual([
      "rest-thread:711",
      "rest-review:812",
    ]);

    const uncoveredRunner = createFakeRunner([
      {
        match: (argv) => isGraphqlQuery(argv, "ReviewThreads"),
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => ({ stdout: { head: { sha: "sha-uncovered" } } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/pulls/42/comments?per_page=100",
        reply: () => ({
          stdout: [
            {
              id: 721,
              in_reply_to_id: null,
              commit_id: "sha-old",
              body: "Old commit inline bug\nRUN_ID: run-old",
              path: "src/a.ts",
              line: 3,
              original_line: 3,
              created_at: "2026-01-01T00:00:30Z",
              user: { login: "cursor[bot]" },
            },
          ],
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/pulls/42/reviews?per_page=100",
        reply: () => ({
          stdout: [
            {
              id: 821,
              state: "COMMENTED",
              commit_id: "sha-uncovered",
              submitted_at: "2026-01-01T00:02:00Z",
              user: { login: "cursor[bot]" },
              body: "<!-- BUGBOT_REVIEW -->\nCursor Bugbot has reviewed your changes using high effort and found 2 potential issues.",
            },
            {
              id: 822,
              state: "COMMENTED",
              commit_id: "sha-uncovered",
              submitted_at: "2026-01-01T00:03:00Z",
              user: { login: "cursor[bot]" },
              body: "<!-- BUGBOT_REVIEW -->\nCursor Bugbot has reviewed your changes and found 0 potential issues.",
            },
          ],
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/issues/42/comments?per_page=100",
        reply: () => ({
          stdout: [
            {
              id: 921,
              created_at: "2026-01-01T00:04:00Z",
              user: { login: "cursor[bot]" },
              body: "<!-- BUGBOT_REVIEW -->\nCursor Bugbot has reviewed your changes and found 1 potential issue.",
            },
          ],
        }),
      },
    ]);

    const uncoveredThreads = await resolveReviewThreads(
      new GhGitHubReader(uncoveredRunner.runner),
      context
    );
    expect(uncoveredThreads.map((thread) => thread.id)).toEqual([
      "rest-thread:721",
      "rest-review:821",
      "rest-issue-comment:921",
    ]);
  });
});

describe("interrogate hardening fixes", () => {
  it("scopes headShaCache to pullRequest() poll, clears on null headRefOid, and refreshes on standalone calls", async () => {
    let headOid: string | null = "sha-1";
    let restSha = "sha-1";
    const pullsLookups: string[] = [];
    const { runner } = createFakeRunner([
      {
        match: (argv) => argv[0] === "gh" && argv[1] === "pr" && argv[2] === "view",
        reply: () => ({
          stdout: {
            mergeable: "MERGEABLE",
            mergeStateStatus: "CLEAN",
            reviewDecision: "",
            headRefOid: headOid,
            headRefName: "feat",
            baseRefName: "main",
            state: "OPEN",
            mergedAt: null,
            isDraft: false,
          },
        }),
      },
      {
        match: (argv) => argv[0] === "gh" && argv[1] === "pr" && argv[2] === "checks",
        reply: () => ({ code: 8, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => isGraphqlQuery(argv, "PrCheckRollup"),
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => isGraphqlQuery(argv, "ReviewThreads"),
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => isGraphqlQuery(argv, "PrCommitStatuses"),
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => {
          pullsLookups.push(restSha);
          return { stdout: { head: { sha: restSha } } };
        },
      },
      {
        match: (argv) =>
          restEndpoint(argv) === "repos/owner/repo/pulls/42/commits?per_page=100",
        reply: () => ({ stdout: [{ sha: "sha-1" }, { sha: "sha-2" }, { sha: "sha-3" }] }),
      },
      {
        match: (argv) => restEndpoint(argv)?.includes("/check-runs") ?? false,
        reply: (argv) => {
          const endpoint = restEndpoint(argv) ?? "";
          const sha = /\/commits\/([^/]+)\/check-runs/.exec(endpoint)?.[1] ?? "";
          return {
            stdout: {
              check_runs: [
                {
                  id: 1,
                  name: `check-${sha}`,
                  status: "completed",
                  conclusion: "success",
                  html_url: "https://github.com/owner/repo/runs/1",
                },
              ],
            },
          };
        },
      },
      {
        match: (argv) => restEndpoint(argv)?.includes("/actions/runs") ?? false,
        reply: () => ({ stdout: { workflow_runs: [] } }),
      },
      {
        match: (argv) => restEndpoint(argv)?.includes("/status") ?? false,
        reply: () => ({ stdout: { state: "success", statuses: [] } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) === "repos/owner/repo/pulls/42/comments?per_page=100" ||
          restEndpoint(argv) === "repos/owner/repo/pulls/42/reviews?per_page=100" ||
          restEndpoint(argv) === "repos/owner/repo/issues/42/comments?per_page=100",
        reply: () => ({ stdout: [] }),
      },
    ]);

    const reader = new GhGitHubReader(runner);
    await reader.pullRequest(context);
    await resolveReviewThreads(reader, context);
    const poll1Checks = await resolveChecks(reader, context);
    const poll1Rollups = await reader.commitRollups(context);
    expect(poll1Checks.checks[0]?.name).toBe("check-sha-1");
    expect(poll1Rollups.find((r) => r.oid === "sha-1")?.state).toBe("SUCCESS");
    expect(pullsLookups).toHaveLength(0);

    restSha = "sha-2";
    const standaloneChecks = await resolveChecks(reader, context);
    expect(standaloneChecks.checks[0]?.name).toBe("check-sha-2");
    expect(pullsLookups).toEqual(["sha-2"]);

    headOid = null;
    restSha = "sha-3";
    await reader.pullRequest(context);
    const afterNullChecks = await resolveChecks(reader, context);
    expect(afterNullChecks.checks[0]?.name).toBe("check-sha-3");
    expect(pullsLookups).toEqual(["sha-2", "sha-3"]);
  });

  it("keeps non-completed workflow_run rerun visible when matching check_runs are still completed from attempt 1", async () => {
    const readerFor = (checkStatus: string, checkConclusion: string | null) => {
      const { runner } = createFakeRunner([
        {
          match: (argv) => argv[0] === "gh" && argv[1] === "pr" && argv[2] === "checks",
          reply: () => ({ code: 8, stderr: "FORBIDDEN" }),
        },
        {
          match: (argv) => isGraphqlQuery(argv, "PrCheckRollup"),
          reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
        },
        {
          match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
          reply: () => ({ stdout: { head: { sha: "sha-rerun" } } }),
        },
        {
          match: (argv) =>
            restEndpoint(argv) ===
            "repos/owner/repo/commits/sha-rerun/check-runs?per_page=100&page=1",
          reply: () => ({
            stdout: {
              check_runs: [
                {
                  id: 11,
                  name: "build",
                  status: checkStatus,
                  conclusion: checkConclusion,
                  details_url: "https://github.com/owner/repo/actions/runs/500/job/1",
                  html_url: "https://github.com/owner/repo/actions/runs/500/job/1",
                  app: { name: "GitHub Actions", slug: "github-actions" },
                  check_suite: { id: 900 },
                },
              ],
            },
          }),
        },
        {
          match: (argv) =>
            restEndpoint(argv) ===
            "repos/owner/repo/actions/runs?head_sha=sha-rerun&per_page=100&page=1",
          reply: () => ({
            stdout: {
              workflow_runs: [
                {
                  id: 500,
                  workflow_id: 77,
                  name: "CI",
                  run_number: 1,
                  run_attempt: 2,
                  status: "in_progress",
                  conclusion: null,
                  check_suite_id: 900,
                  html_url: "https://github.com/owner/repo/actions/runs/500",
                },
              ],
            },
          }),
        },
        {
          match: (argv) =>
            restEndpoint(argv) ===
            "repos/owner/repo/commits/sha-rerun/status?per_page=100",
          reply: () => ({ stdout: { state: "success", statuses: [] } }),
        },
      ]);
      return new GhGitHubReader(runner);
    };

    const rerunRead = await resolveChecks(readerFor("completed", "success"), context);
    expect(rerunRead.checks.map((c) => `${c.name}:${c.kind}`)).toEqual([
      "build:passed",
      "CI:pending",
    ]);

    const activeCoveredRead = await resolveChecks(readerFor("in_progress", null), context);
    expect(activeCoveredRead.checks.map((c) => `${c.name}:${c.kind}`)).toEqual([
      "build:pending",
    ]);
  });

  it("throws retryable WatcherQueryError on empty-stderr graphql exit-1 and GraphQL RATE_LIMITED errors", async () => {
    const emptyStderrContext = {
      owner: "blocked",
      repo: "repo",
      number: parsePrNumber(403),
    };
    const emptyStderrRunner = createFakeRunner([
      {
        match: (argv) => argv[0] === "gh" && argv[1] === "pr" && argv[2] === "checks",
        reply: () => ({ code: 8, stderr: "" }),
      },
      {
        match: (argv) => isGraphqlQuery(argv, "PrCheckRollup"),
        reply: () => ({ code: 1, stderr: "" }),
      },
      {
        match: (argv) => isGraphqlQuery(argv, "ReviewThreads"),
        reply: () => ({ code: 1, stderr: "" }),
      },
    ]);
    const emptyReader = new GhGitHubReader(emptyStderrRunner.runner);
    await expect(resolveChecks(emptyReader, emptyStderrContext)).rejects.toBeInstanceOf(
      WatcherQueryError
    );
    await expect(
      resolveReviewThreads(emptyReader, emptyStderrContext)
    ).rejects.toBeInstanceOf(WatcherQueryError);

    const rateLimitRunner = createFakeRunner([
      {
        match: (argv) => isGraphqlQuery(argv, "PrCheckRollup"),
        reply: () => ({
          stdout: {
            errors: [{ type: "RATE_LIMITED", message: "API rate limit exceeded" }],
            data: null,
          },
        }),
      },
      {
        match: (argv) => isGraphqlQuery(argv, "ReviewThreads"),
        reply: () => ({
          stdout: {
            errors: [{ type: "RATE_LIMITED", message: "API rate limit exceeded" }],
            data: null,
          },
        }),
      },
      {
        match: (argv) => isGraphqlQuery(argv, "PrCommitStatuses"),
        reply: () => ({
          stdout: {
            errors: [{ type: "RATE_LIMITED", message: "API rate limit exceeded" }],
            data: null,
          },
        }),
      },
    ]);
    const rateReader = new GhGitHubReader(rateLimitRunner.runner);
    await expect(rateReader.checkRollupPage(context, null)).rejects.toThrow(
      /rate limit/i
    );
    await expect(rateReader.reviewThreadPage(context, null)).rejects.toThrow(
      /rate limit/i
    );
    await expect(rateReader.commitRollups(context)).rejects.toThrow(/rate limit/i);

    const fieldNotFoundRunner = createFakeRunner([
      {
        match: (argv) => argv[0] === "gh" && argv[1] === "pr" && argv[2] === "checks",
        reply: () => ({ code: 8, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => isGraphqlQuery(argv, "PrCheckRollup"),
        reply: () => ({
          stdout: {
            errors: [
              {
                type: "NOT_FOUND",
                message: "Field 'statusCheckRollup' does not exist on type 'Commit'",
                path: ["repository", "pullRequest", "commits", "nodes", "0", "commit", "statusCheckRollup"],
              },
            ],
            data: null,
          },
        }),
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => ({ stdout: { head: { sha: "sha-fnf" } } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-fnf/check-runs?per_page=100&page=1",
        reply: () => ({
          stdout: {
            check_runs: [
              {
                id: 9,
                name: "ci",
                status: "completed",
                conclusion: "success",
                html_url: "https://github.com/owner/repo/runs/9",
              },
            ],
          },
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/actions/runs?head_sha=sha-fnf&per_page=100&page=1",
        reply: () => ({ stdout: { workflow_runs: [] } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-fnf/status?per_page=100",
        reply: () => ({ stdout: { state: "success", statuses: [] } }),
      },
    ]);
    const fnfChecks = await resolveChecks(
      new GhGitHubReader(fieldNotFoundRunner.runner),
      context
    );
    expect(fnfChecks.checks[0]?.name).toBe("ci");
  });

  it("degrades gracefully when actions/runs returns 403 permission denial while propagating rate-limit errors", async () => {
    const { runner: forbiddenRunsRunner } = createFakeRunner([
      {
        match: (argv) => argv[0] === "gh" && argv[1] === "pr" && argv[2] === "checks",
        reply: () => ({ code: 8, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => isGraphqlQuery(argv, "PrCheckRollup"),
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => ({ stdout: { head: { sha: "sha-403" } } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-403/check-runs?per_page=100&page=1",
        reply: () => ({
          stdout: {
            check_runs: [
              {
                id: 10,
                name: "unit-tests",
                status: "completed",
                conclusion: "success",
                html_url: "https://github.com/owner/repo/runs/10",
              },
            ],
          },
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/actions/runs?head_sha=sha-403&per_page=100&page=1",
        reply: () => ({
          code: 1,
          stderr: "gh: Resource not accessible by integration (HTTP 403)",
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-403/status?per_page=100",
        reply: () => ({ stdout: { state: "success", statuses: [] } }),
      },
    ]);
    const read = await resolveChecks(new GhGitHubReader(forbiddenRunsRunner), context);
    expect(read.checks.map((c) => c.name)).toEqual(["unit-tests"]);

    const { runner: rateLimitRunsRunner } = createFakeRunner([
      {
        match: (argv) => argv[0] === "gh" && argv[1] === "pr" && argv[2] === "checks",
        reply: () => ({ code: 8, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => isGraphqlQuery(argv, "PrCheckRollup"),
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => ({ stdout: { head: { sha: "sha-429" } } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-429/check-runs?per_page=100&page=1",
        reply: () => ({ stdout: { check_runs: [] } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/actions/runs?head_sha=sha-429&per_page=100&page=1",
        reply: () => ({
          code: 1,
          stderr: "gh: API rate limit exceeded (HTTP 403)",
        }),
      },
    ]);
    await expect(
      resolveChecks(new GhGitHubReader(rateLimitRunsRunner), context)
    ).rejects.toThrow(/rate limit/i);
  });

  it("preserves non-inline Bugbot comments with distinct BUGBOT_BUG_IDs sharing a RUN_ID while deduplicating duplicates and plain summaries", async () => {
    const { runner } = createFakeRunner([
      {
        match: (argv) => isGraphqlQuery(argv, "ReviewThreads"),
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => ({ stdout: { head: { sha: "sha-bugids" } } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) === "repos/owner/repo/pulls/42/comments?per_page=100",
        reply: () => ({
          stdout: [
            {
              id: 1,
              in_reply_to_id: null,
              commit_id: "sha-bugids",
              body: "Inline bug 1\nRUN_ID: run-shared\nBUGBOT_BUG_ID: bug-1",
              path: "src/a.ts",
              line: 5,
              original_line: 5,
              created_at: "2026-01-01T00:00:00Z",
              user: { login: "cursor[bot]" },
            },
          ],
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) === "repos/owner/repo/pulls/42/reviews?per_page=100",
        reply: () => ({
          stdout: [
            {
              id: 2,
              state: "COMMENTED",
              commit_id: "sha-bugids",
              submitted_at: "2026-01-01T00:01:00Z",
              user: { login: "cursor[bot]" },
              body: "Review duplicate of inline bug\nRUN_ID: run-shared\nBUGBOT_BUG_ID: bug-1",
            },
            {
              id: 3,
              state: "COMMENTED",
              commit_id: "sha-bugids",
              submitted_at: "2026-01-01T00:02:00Z",
              user: { login: "cursor[bot]" },
              body: "Second distinct bug\nRUN_ID: run-shared\nBUGBOT_BUG_ID: bug-2",
            },
          ],
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) === "repos/owner/repo/issues/42/comments?per_page=100",
        reply: () => ({
          stdout: [
            {
              id: 4,
              created_at: "2026-01-01T00:03:00Z",
              user: { login: "cursor[bot]" },
              body: "Summary without bug id\nRUN_ID: run-shared\n<!-- DESCRIPTION START -->",
            },
            {
              id: 5,
              created_at: "2026-01-01T00:04:00Z",
              user: { login: "cursor[bot]" },
              body: "Third distinct bug\nRUN_ID: run-shared\nBUGBOT_BUG_ID: bug-3",
            },
          ],
        }),
      },
    ]);

    const threads = await resolveReviewThreads(new GhGitHubReader(runner), context);
    expect(threads.map((thread) => thread.id)).toEqual([
      "rest-thread:1",
      "rest-review:3",
      "rest-issue-comment:5",
    ]);
  });

  it("falls back to actions/runs and /jobs when commits/check-runs returns 403 and tracks unobservable PRs", async () => {
    let checkRunsAllowed = false;
    const { runner } = createFakeRunner([
      {
        match: (argv) => argv[0] === "gh" && argv[1] === "pr" && argv[2] === "checks",
        reply: () => ({ code: 8, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => isGraphqlQuery(argv, "PrCheckRollup"),
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => ({ stdout: { head: { sha: "sha-403-jobs" } } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-403-jobs/check-runs?per_page=100&page=1",
        reply: () =>
          checkRunsAllowed
            ? {
                stdout: {
                  check_runs: [
                    {
                      id: 10,
                      name: "Cursor Bugbot",
                      status: "completed",
                      conclusion: "success",
                      html_url: "https://github.com/owner/repo/runs/10",
                    },
                  ],
                },
              }
            : {
                code: 1,
                stderr: "gh: Resource not accessible by integration (HTTP 403)",
              },
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/actions/runs?head_sha=sha-403-jobs&per_page=100&page=1",
        reply: () => ({
          stdout: {
            workflow_runs: [
              {
                id: 880,
                workflow_id: 12,
                name: "CI",
                run_number: 1,
                run_attempt: 1,
                status: "completed",
                conclusion: "success",
                html_url: "https://github.com/owner/repo/actions/runs/880",
              },
            ],
          },
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/actions/runs/880/jobs?per_page=100&page=1",
        reply: () => ({
          stdout: {
            jobs: [
              {
                id: 1,
                name: "unit-tests",
                status: "completed",
                conclusion: "success",
                html_url: "https://github.com/owner/repo/actions/runs/880/job/1",
                workflow_name: "CI",
              },
              {
                id: 2,
                name: "lint",
                status: "completed",
                conclusion: "success",
                html_url: "https://github.com/owner/repo/actions/runs/880/job/2",
                workflow_name: "CI",
              },
            ],
          },
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-403-jobs/status?per_page=100",
        reply: () => ({ stdout: { state: "pending", statuses: [] } }),
      },
    ]);

    const reader = new GhGitHubReader(runner);
    const read = await resolveChecks(reader, context);
    expect(read.source).toBe("graphql-rollup");
    expect(read.checks).toEqual([
      {
        name: "unit-tests",
        description: "",
        link: "https://github.com/owner/repo/actions/runs/880/job/1",
        workflow: "CI",
        kind: "passed",
        reportedState: "SUCCESS",
      },
      {
        name: "lint",
        description: "",
        link: "https://github.com/owner/repo/actions/runs/880/job/2",
        workflow: "CI",
        kind: "passed",
        reportedState: "SUCCESS",
      },
    ]);
    expect(reader.hasUnobservableExternalChecks(context.number)).toBe(true);
    expect(reader.anyUnobservableExternalChecks()).toBe(true);

    checkRunsAllowed = true;
    await resolveChecks(reader, context);
    expect(reader.hasUnobservableExternalChecks(context.number)).toBe(false);
    expect(reader.anyUnobservableExternalChecks()).toBe(false);
  });

  it("clears unobservable external checks when gh pr checks recovers after a transient 403", async () => {
    let fastPathRecovered = false;
    const { runner } = createFakeRunner([
      {
        match: (argv) => argv[0] === "gh" && argv[1] === "pr" && argv[2] === "checks",
        reply: () =>
          fastPathRecovered
            ? {
                stdout: [
                  {
                    name: "unit-tests",
                    state: "SUCCESS",
                    bucket: "pass",
                    description: "",
                    link: "https://github.com/owner/repo/actions/runs/900/job/1",
                    workflow: "CI",
                  },
                ],
              }
            : { code: 1, stderr: "Resource not accessible by integration" },
      },
      {
        match: (argv) => isGraphqlQuery(argv, "PrCheckRollup"),
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => ({ stdout: { head: { sha: "sha-fast-recover" } } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-fast-recover/check-runs?per_page=100&page=1",
        reply: () => ({ code: 1, stderr: "Resource not accessible by integration" }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/actions/runs?head_sha=sha-fast-recover&per_page=100&page=1",
        reply: () => ({
          stdout: {
            workflow_runs: [
              {
                id: 900,
                workflow_id: 12,
                name: "CI",
                run_number: 1,
                run_attempt: 1,
                status: "completed",
                conclusion: "success",
                html_url: "https://github.com/owner/repo/actions/runs/900",
              },
            ],
          },
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/actions/runs/900/jobs?per_page=100&page=1",
        reply: () => ({
          stdout: {
            jobs: [
              {
                id: 1,
                name: "unit-tests",
                status: "completed",
                conclusion: "success",
                html_url: "https://github.com/owner/repo/actions/runs/900/job/1",
                workflow_name: "CI",
              },
            ],
          },
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-fast-recover/status?per_page=100",
        reply: () => ({ stdout: { state: "success", statuses: [] } }),
      },
    ]);

    const reader = new GhGitHubReader(runner);
    await resolveChecks(reader, context);
    expect(reader.hasUnobservableExternalChecks(context.number)).toBe(true);
    expect(reader.anyUnobservableExternalChecks()).toBe(true);

    fastPathRecovered = true;
    const recovered = await resolveChecks(reader, context);
    expect(recovered.source).toBe("gh-pr-checks");
    expect(reader.hasUnobservableExternalChecks(context.number)).toBe(false);
    expect(reader.anyUnobservableExternalChecks()).toBe(false);
  });

  it("clears unobservable external checks when GraphQL statusCheckRollup recovers after a transient 403", async () => {
    let graphqlRecovered = false;
    const { runner } = createFakeRunner([
      {
        match: (argv) => argv[0] === "gh" && argv[1] === "pr" && argv[2] === "checks",
        reply: () => ({ code: 1, stderr: "Resource not accessible by integration" }),
      },
      {
        match: (argv) => isGraphqlQuery(argv, "PrCheckRollup"),
        reply: () =>
          graphqlRecovered
            ? {
                stdout: {
                  data: {
                    repository: {
                      pullRequest: {
                        commits: {
                          nodes: [
                            {
                              commit: {
                                statusCheckRollup: {
                                  contexts: {
                                    pageInfo: { hasNextPage: false, endCursor: null },
                                    nodes: [
                                      {
                                        __typename: "CheckRun",
                                        name: "unit-tests",
                                        status: "COMPLETED",
                                        conclusion: "SUCCESS",
                                        detailsUrl:
                                          "https://github.com/owner/repo/actions/runs/901/job/1",
                                      },
                                    ],
                                  },
                                },
                              },
                            },
                          ],
                        },
                      },
                    },
                  },
                },
              }
            : { code: 1, stderr: "FORBIDDEN" },
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => ({ stdout: { head: { sha: "sha-gql-recover" } } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-gql-recover/check-runs?per_page=100&page=1",
        reply: () => ({ code: 1, stderr: "Resource not accessible by integration" }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/actions/runs?head_sha=sha-gql-recover&per_page=100&page=1",
        reply: () => ({
          stdout: {
            workflow_runs: [
              {
                id: 901,
                workflow_id: 12,
                name: "CI",
                run_number: 1,
                run_attempt: 1,
                status: "completed",
                conclusion: "success",
                html_url: "https://github.com/owner/repo/actions/runs/901",
              },
            ],
          },
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/actions/runs/901/jobs?per_page=100&page=1",
        reply: () => ({
          stdout: {
            jobs: [
              {
                id: 1,
                name: "unit-tests",
                status: "completed",
                conclusion: "success",
                html_url: "https://github.com/owner/repo/actions/runs/901/job/1",
                workflow_name: "CI",
              },
            ],
          },
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-gql-recover/status?per_page=100",
        reply: () => ({ stdout: { state: "success", statuses: [] } }),
      },
    ]);

    const reader = new GhGitHubReader(runner);
    await resolveChecks(reader, context);
    expect(reader.hasUnobservableExternalChecks(context.number)).toBe(true);
    expect(reader.anyUnobservableExternalChecks()).toBe(true);

    graphqlRecovered = true;
    const recovered = await resolveChecks(reader, context);
    expect(recovered.source).toBe("graphql-rollup");
    expect(reader.hasUnobservableExternalChecks(context.number)).toBe(false);
    expect(reader.anyUnobservableExternalChecks()).toBe(false);
  });

  it("fails closed when check-runs is 403 and no Actions runs or statuses exist", async () => {
    const { runner } = createFakeRunner([
      {
        match: (argv) => argv[0] === "gh" && argv[1] === "pr" && argv[2] === "checks",
        reply: () => ({ code: 8, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => isGraphqlQuery(argv, "PrCheckRollup"),
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => ({ stdout: { head: { sha: "sha-empty-403" } } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-empty-403/check-runs?per_page=100&page=1",
        reply: () => ({ code: 1, stderr: "Resource not accessible by integration" }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/actions/runs?head_sha=sha-empty-403&per_page=100&page=1",
        reply: () => ({ stdout: { workflow_runs: [] } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-empty-403/status?per_page=100",
        reply: () => ({ code: 1, stderr: "Resource not accessible by integration" }),
      },
    ]);

    const reader = new GhGitHubReader(runner);
    await expect(resolveChecks(reader, context)).rejects.toBeInstanceOf(ChecksUnavailable);
    expect(reader.hasUnobservableExternalChecks(context.number)).toBe(true);
  });

  it("paginates REST PR commits beyond 100 commits so headSha on page 2 is included", async () => {
    const page1Commits = Array.from({ length: 100 }, (_, idx) => ({
      sha: `sha-p1-${idx + 1}`,
    }));
    const { runner } = createFakeRunner([
      {
        match: (argv) => isGraphqlQuery(argv, "PrCommitStatuses"),
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => ({ stdout: { head: { sha: "sha-p2-head" } } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) === "repos/owner/repo/pulls/42/commits?per_page=100",
        reply: () => ({ stdout: page1Commits }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/pulls/42/commits?per_page=100&page=2",
        reply: () => ({
          stdout: [{ sha: "sha-p2-prev" }, { sha: "sha-p2-head" }],
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-p2-head/check-runs?per_page=100&page=1",
        reply: () => ({
          stdout: {
            check_runs: [
              { name: "ci", status: "completed", conclusion: "success" },
            ],
          },
        }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/actions/runs?head_sha=sha-p2-head&per_page=100&page=1",
        reply: () => ({ stdout: { workflow_runs: [] } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) ===
          "repos/owner/repo/commits/sha-p2-head/status?per_page=100",
        reply: () => ({ stdout: { state: "success", statuses: [] } }),
      },
    ]);

    const rollups = await new GhGitHubReader(runner).commitRollups(context);
    expect(rollups).toHaveLength(102);
    expect(rollups[0]).toEqual({ oid: "sha-p1-1", state: null });
    expect(rollups[100]).toEqual({ oid: "sha-p2-prev", state: null });
    expect(rollups[101]).toEqual({ oid: "sha-p2-head", state: "SUCCESS" });
  });

  it("records degraded external review banners in GraphQL and REST comment paths and ignores human comments", async () => {
    const { runner: gqlRunner } = createFakeRunner([
      {
        match: (argv) => argv[0] === "gh" && argv[1] === "api" && argv[2] === "graphql",
        reply: () => ({
          stdout: {
            data: {
              repository: {
                pullRequest: {
                  comments: {
                    nodes: [
                      {
                        body: "rate limit exceeded in my local test",
                        createdAt: "2026-12-21T00:00:00Z",
                        author: { login: "alice" },
                      },
                      {
                        body: "Bugbot couldn't run - usage limit reached",
                        createdAt: "2026-12-21T00:00:30Z",
                        author: { login: "cursor_fan" },
                      },
                      {
                        body: "Bugbot couldn't run - usage limit reached",
                        createdAt: "2026-12-21T00:01:00Z",
                        author: { login: "cursor" },
                      },
                      {
                        body: "Bugbot couldn't run - usage limit reached",
                        createdAt: "2026-12-21T00:01:30Z",
                        author: { login: "cursor[bot]" },
                      },
                    ],
                  },
                  reviewThreads: {
                    pageInfo: { hasNextPage: false, endCursor: null },
                    nodes: [],
                  },
                },
              },
            },
          },
        }),
      },
    ]);
    const gqlReader = new GhGitHubReader(gqlRunner);
    await gqlReader.reviewThreadPage(context, null);
    expect(gqlReader.anyDegradedExternalReviews()).toBe(true);
    expect(gqlReader.getDegradedExternalReviews(context.number)).toEqual([
      "cursor: Bugbot couldn't run - usage limit reached",
      "cursor[bot]: Bugbot couldn't run - usage limit reached",
    ]);

    const { runner: restRunner } = createFakeRunner([
      {
        match: (argv) => argv[0] === "gh" && argv[1] === "api" && argv[2] === "graphql",
        reply: () => ({ code: 1, stderr: "FORBIDDEN" }),
      },
      {
        match: (argv) => restEndpoint(argv) === "repos/owner/repo/pulls/42",
        reply: () => ({ stdout: { head: { sha: "sha-degraded" } } }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) === "repos/owner/repo/pulls/42/comments?per_page=100",
        reply: () => ({ stdout: [] }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) === "repos/owner/repo/pulls/42/reviews?per_page=100",
        reply: () => ({ stdout: [] }),
      },
      {
        match: (argv) =>
          restEndpoint(argv) === "repos/owner/repo/issues/42/comments?per_page=100",
        reply: () => ({
          stdout: [
            {
              id: 7,
              body: "Review skipped due to rate limit exceeded",
              user: { login: "coderabbitai[bot]" },
              created_at: "2026-12-21T00:02:00Z",
            },
          ],
        }),
      },
    ]);
    const restReader = new GhGitHubReader(restRunner);
    await restReader.reviewThreadPage(context, null);
    expect(restReader.anyDegradedExternalReviews()).toBe(true);
    expect(restReader.getDegradedExternalReviews(context.number)).toEqual([
      "coderabbitai[bot]: Review skipped due to rate limit exceeded",
    ]);
  });
});


