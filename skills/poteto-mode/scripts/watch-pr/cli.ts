import { setTimeout as delay } from "node:timers/promises";
import {
  Command,
  CommanderError,
  InvalidArgumentError,
  Option,
} from "commander";
import {
  GhGitHubReader,
  WatcherQueryError,
  discoverStack,
  resolveContext,
} from "./github.ts";
import {
  runQueued,
  runSimple,
  statusQueryVerdict,
  verdictFactory,
  type WatchClock,
} from "./policy.ts";
import { renderJson, renderPretty } from "./render.ts";
import type * as T from "./types.ts";
import { nonEmpty, parsePrNumber } from "./types.ts";
export interface CliOptions {
  readonly owner: string | null;
  readonly repo: string | null;
  readonly pr: T.PrNumber | null;
  readonly mode: T.WatchMode;
  readonly stackPrs: readonly T.PrNumber[];
  readonly statusOnly: boolean;
  readonly pretty: boolean;
  readonly polling: T.PollingOptions;
}
function positiveNumber(value: string): number {
  const parsed = Number(value);
  if (!Number.isFinite(parsed) || parsed <= 0)
    throw new InvalidArgumentError("must be greater than zero");
  return parsed;
}
function nonNegativeNumber(value: string): number {
  const parsed = Number(value);
  if (!Number.isFinite(parsed) || parsed < 0)
    throw new InvalidArgumentError("must be zero or greater");
  return parsed;
}
function positiveInteger(value: string): number {
  const parsed = Number(value);
  if (!Number.isInteger(parsed) || parsed <= 0)
    throw new InvalidArgumentError("must be a positive integer");
  return parsed;
}
function prNumber(value: string): T.PrNumber {
  try {
    return parsePrNumber(Number(value.replace(/^#/, "")));
  } catch {
    throw new InvalidArgumentError("must be a positive integer");
  }
}
function stackPrList(value: string): T.NonEmpty<T.PrNumber> {
  const numbers = value.split(",").map((part) => prNumber(part.trim()));
  if (new Set(numbers).size !== numbers.length)
    throw new InvalidArgumentError("contains a duplicate PR");
  const parsed = nonEmpty(numbers);
  if (parsed === null) throw new InvalidArgumentError("cannot be empty");
  return parsed;
}
interface RawOptions {
  readonly owner?: string;
  readonly repo?: string;
  readonly pr?: T.PrNumber;
  readonly stack: boolean;
  readonly queuedStack: boolean;
  readonly stackPrs?: T.NonEmpty<T.PrNumber>;
  readonly interval: number;
  readonly sweepInterval: number;
  readonly timeout: number;
  readonly maxQueryErrors: number;
  readonly statusOnly: boolean;
  readonly allowDraft: boolean;
  readonly pretty: boolean;
}
export function parseArgs(
  argv: readonly string[],
  io: Pick<CliRuntime, "stdout" | "stderr">
): CliOptions {
  let positionalPr: T.PrNumber | undefined;
  const program = new Command("watch-pr")
    .description(
      "Watch one pull request, a connected stack, or an immutable queued stack.\nJSON (NDJSON while polling) is the default; --pretty renders human text."
    )
    .configureOutput({ writeOut: io.stdout, writeErr: io.stderr })
    .exitOverride()
    .allowExcessArguments(false)
    .argument("[pr]", "pull request number", (value: string) => {
      positionalPr = prNumber(value);
      return positionalPr;
    })
    .option("--owner <owner>", "GitHub repository owner")
    .option("--repo <repo>", "GitHub repository name")
    .option("--pr <number>", "pull request number", prNumber)
    .addOption(
      new Option("--stack", "watch the connected open stack")
        .default(false)
        .conflicts("queuedStack")
    )
    .option(
      "--queued-stack",
      "watch the captured stack until all PRs merge",
      false
    )
    .option(
      "--stack-prs <n,...>",
      "frozen bottom-to-top queue (queued mode only)",
      stackPrList
    )
    .option("--interval <seconds>", "poll interval", positiveNumber, 60)
    .option(
      "--sweep-interval <seconds>",
      "whole-stack sweep interval",
      positiveNumber,
      300
    )
    .option(
      "--timeout <seconds>",
      "deadline; 0 disables it",
      nonNegativeNumber,
      0
    )
    .option(
      "--max-query-errors <count>",
      "consecutive query-error budget",
      positiveInteger,
      5
    )
    .option("--status-only", "print one status table and exit 0", false)
    .option("--allow-draft", "do not treat a draft as a merge gate", false)
    .option("--pretty", "render human text instead of JSON", false);
  program.parse(argv, { from: "user" });
  const raw = program.opts<RawOptions>();
  if (positionalPr !== undefined && raw.pr !== undefined)
    program.error("error: cannot specify both positional [pr] and --pr");
  if (raw.stackPrs !== undefined && !raw.queuedStack)
    program.error("error: --stack-prs requires --queued-stack");
  return {
    owner: raw.owner ?? null,
    repo: raw.repo ?? null,
    pr: positionalPr ?? raw.pr ?? null,
    mode: raw.queuedStack ? "queued-stack" : raw.stack ? "stack" : "single",
    stackPrs: raw.stackPrs ?? [],
    statusOnly: raw.statusOnly,
    pretty: raw.pretty,
    polling: {
      interval: raw.interval,
      sweepInterval: raw.sweepInterval,
      timeout: raw.timeout,
      maxQueryErrors: raw.maxQueryErrors,
      allowDraft: raw.allowDraft,
    },
  };
}
export interface CliRuntime {
  readonly reader: T.GitHubReader;
  readonly clock: WatchClock;
  readonly stdout: (value: string) => void;
  readonly stderr: (value: string) => void;
}
function realRuntime(): CliRuntime {
  return {
    reader: new GhGitHubReader(),
    clock: {
      now: () => performance.now() / 1_000,
      observedAt: () => new Date().toISOString(),
      sleep: async (seconds) => {
        await delay(seconds * 1_000);
      },
    },
    stdout: (value) => process.stdout.write(value),
    stderr: (value) => process.stderr.write(value),
  };
}
type UnobservableCheckReader = T.GitHubReader & {
  hasUnobservableExternalChecks?(pr: T.PrNumber): boolean;
  anyUnobservableExternalChecks?(): boolean;
  getDegradedExternalReviews?(pr: T.PrNumber): readonly string[];
  anyDegradedExternalReviews?(): boolean;
  getAllDegradedExternalReviewReasons?(): readonly string[];
};

const CONFIRMED_CLEAN_MERGE_STATES: ReadonlySet<T.MergeStateStatus> = new Set([
  "CLEAN",
  "HAS_HOOKS",
]);

function isPrUnobservable(
  reader: UnobservableCheckReader,
  pr: T.PrNumber
): boolean {
  return (
    reader.hasUnobservableExternalChecks?.(pr) ??
    reader.anyUnobservableExternalChecks?.() ??
    false
  );
}

function hasBlockedUnobservableState(
  verdict: T.WatcherVerdict,
  reader: UnobservableCheckReader
): boolean {
  if (verdict.kind === "READY") {
    const prs =
      verdict.scope.kind === "single" ? [verdict.scope.pr] : verdict.scope.prs;
    return prs.some(
      (pr) =>
        pr.kind === "ready-pr" &&
        isPrUnobservable(reader, pr.context.number) &&
        (pr.proof.ci.github.mergeStateStatus === "BLOCKED" ||
          !CONFIRMED_CLEAN_MERGE_STATES.has(pr.proof.ci.github.mergeStateStatus))
    );
  }
  if (verdict.kind === "STATUS") {
    return verdict.rows.some(
      (row) =>
        row.kind === "open" &&
        isPrUnobservable(reader, row.context.number) &&
        (row.facts.mergeStateStatus === "BLOCKED" ||
          !CONFIRMED_CLEAN_MERGE_STATES.has(row.facts.mergeStateStatus))
    );
  }
  return false;
}

function collectDegradedReviewReasons(
  verdict: T.WatcherVerdict,
  reader: UnobservableCheckReader
): readonly string[] {
  const collected = new Set<string>();
  const addForPr = (pr: T.PrNumber): void => {
    for (const reason of reader.getDegradedExternalReviews?.(pr) ?? []) {
      collected.add(reason);
    }
  };
  if (verdict.kind === "READY") {
    const prs =
      verdict.scope.kind === "single" ? [verdict.scope.pr] : verdict.scope.prs;
    for (const pr of prs) addForPr(pr.context.number);
  } else if (verdict.kind === "STATUS") {
    for (const row of verdict.rows) {
      if (row.kind === "open") addForPr(row.context.number);
    }
  }
  if (collected.size === 0) {
    for (const reason of reader.getAllDegradedExternalReviewReasons?.() ?? []) {
      collected.add(reason);
    }
  }
  return [...collected];
}

function formatVerdict(
  verdict: T.WatcherVerdict,
  reader: UnobservableCheckReader,
  pretty: boolean
): { readonly output: string; readonly exitCode: number } {
  const anyUnobservable = reader.anyUnobservableExternalChecks?.() ?? false;
  const anyDegraded = reader.anyDegradedExternalReviews?.() ?? false;
  const degradedReasons = anyDegraded
    ? collectDegradedReviewReasons(verdict, reader)
    : [];
  if (!anyUnobservable && !anyDegraded) {
    return {
      output: pretty ? renderPretty(verdict) : renderJson(verdict),
      exitCode: verdict.terminal ? verdict.exitCode : 0,
    };
  }
  const blockedUnobservable =
    anyUnobservable && hasBlockedUnobservableState(verdict, reader);
  const overrideExit =
    blockedUnobservable &&
    verdict.terminal &&
    verdict.exitCode === 0 &&
    verdict.kind === "READY"
      ? 4
      : verdict.terminal
        ? verdict.exitCode
        : 0;
  if (!pretty) {
    const payload = {
      ...verdict,
      ...(verdict.terminal ? { exitCode: overrideExit } : {}),
      ...(anyUnobservable ? { external_checks_unobservable: true } : {}),
      ...(blockedUnobservable ? { blocked_unobservable_checks: true } : {}),
      ...(anyDegraded
        ? {
            external_review_degraded: true,
            external_review_degraded_reasons: degradedReasons,
          }
        : {}),
    };
    return {
      output: `${JSON.stringify(payload)}\n`,
      exitCode: overrideExit,
    };
  }
  const banners: string[] = [];
  if (anyUnobservable) {
    banners.push(
      blockedUnobservable
        ? `BLOCKER: external checks were unobservable (HTTP 403 on check-runs) while merge state is blocked or unconfirmed (exitCode=${overrideExit})`
        : "WARNING: external checks were unobservable (HTTP 403 on check-runs); external GitHub App checks could not be verified"
    );
  }
  if (anyDegraded) {
    const detail =
      degradedReasons.length > 0
        ? degradedReasons.join("; ")
        : "external review bot reported outage or quota limit";
    banners.push(`WARNING: external review bot degraded (${detail})`);
  }
  return {
    output: `${banners.join("\n")}\n${renderPretty(verdict)}`,
    exitCode: overrideExit,
  };
}

export async function main(
  argv: readonly string[],
  runtime: CliRuntime = realRuntime()
): Promise<number> {
  let options: CliOptions;
  try {
    options = parseArgs(argv, runtime);
  } catch (error) {
    if (!(error instanceof CommanderError)) throw error;
    return error.exitCode === 0 ? 0 : 64;
  }
  const trackerReader = runtime.reader as UnobservableCheckReader;
  const emit = (verdict: T.ProgressVerdict): void =>
    runtime.stdout(formatVerdict(verdict, trackerReader, options.pretty).output);
  let contexts: T.NonEmpty<T.PrContext>;
  try {
    const seed = await resolveContext({
      reader: runtime.reader,
      owner: options.owner,
      repo: options.repo,
      pr: options.pr ?? options.stackPrs[0] ?? null,
    });
    contexts =
      nonEmpty(options.stackPrs.map((number) => ({ ...seed, number }))) ??
      (options.mode === "single"
        ? [seed]
        : await discoverStack(runtime.reader, seed));
  } catch (error) {
    if (!(error instanceof WatcherQueryError)) throw error;
    const verdict = statusQueryVerdict(
      verdictFactory(runtime.clock, options.mode),
      1,
      error.failure
    );
    const formatted = formatVerdict(verdict, trackerReader, options.pretty);
    runtime.stdout(formatted.output);
    return formatted.exitCode;
  }
  const dependencies = { reader: runtime.reader, clock: runtime.clock, emit };
  const verdict =
    options.mode === "queued-stack" && !options.statusOnly
      ? await runQueued({ dependencies, contexts, options: options.polling })
      : await runSimple({
          dependencies,
          contexts,
          mode: options.mode,
          statusOnly: options.statusOnly,
          options: options.polling,
        });
  const formatted = formatVerdict(verdict, trackerReader, options.pretty);
  runtime.stdout(formatted.output);
  return formatted.exitCode;
}
