import { describe, expect, it } from "bun:test";
import { type CliRuntime, main, parseArgs } from "./cli.ts";
import { fakeReader, passingCheck } from "./fakes.test-helper.ts";
import { renderJson, renderPretty } from "./render.ts";
import type { GitHubReader, WatcherVerdict } from "./types.ts";
import { parsePrNumber } from "./types.ts";

const silentIo = { stdout: () => {}, stderr: () => {} };

function testRuntime(reader: GitHubReader): {
  readonly runtime: CliRuntime;
  readonly stdout: string[];
  readonly stderr: string[];
} {
  const stdout: string[] = [];
  const stderr: string[] = [];
  return {
    stdout,
    stderr,
    runtime: {
      reader,
      clock: {
        now: () => 0,
        observedAt: () => "2026-07-26T00:00:00.000Z",
        async sleep() {
          throw new Error("test unexpectedly slept");
        },
      },
      stdout: (value) => stdout.push(value),
      stderr: (value) => stderr.push(value),
    },
  };
}

describe("parseArgs", () => {
  it("uses the specified defaults", () => {
    expect(parseArgs([], silentIo)).toMatchObject({
      owner: null,
      repo: null,
      pr: null,
      mode: "single",
      stackPrs: [],
      statusOnly: false,
      pretty: false,
      polling: {
        interval: 60,
        sweepInterval: 300,
        timeout: 0,
        maxQueryErrors: 5,
        allowDraft: false,
      },
    });
  });

  it("parses a frozen queued stack bottom-to-top", () => {
    const parsed = parseArgs(
      [
        "--queued-stack",
        "--stack-prs",
        "#10, 11,#12",
        "--interval",
        "2.5",
        "--sweep-interval",
        "30",
        "--timeout",
        "0",
        "--max-query-errors",
        "3",
        "--allow-draft",
        "--pretty",
      ],
      silentIo
    );
    expect(parsed.mode).toBe("queued-stack");
    expect(parsed.stackPrs.map(Number)).toEqual([10, 11, 12]);
    expect(parsed.polling).toEqual({
      interval: 2.5,
      sweepInterval: 30,
      timeout: 0,
      maxQueryErrors: 3,
      allowDraft: true,
    });
    expect(parsed.pretty).toBe(true);
  });

  it("accepts an optional positional PR matching --pr", () => {
    expect(parseArgs(["42"], silentIo)).toMatchObject({
      pr: parsePrNumber(42),
      mode: "single",
    });
    expect(parseArgs(["#42", "--stack", "--pretty"], silentIo)).toMatchObject({
      pr: parsePrNumber(42),
      mode: "stack",
      pretty: true,
    });
    expect(parseArgs(["--pr", "42"], silentIo)).toEqual(
      parseArgs(["42"], silentIo)
    );
  });

  it("rejects every invalid mode and numeric shape as usage", async () => {
    const invalid = [
      ["--unknown"],
      ["0"],
      ["abc"],
      ["42", "43"],
      ["42", "--pr", "42"],
      ["42", "--pr", "99"],
      ["--pr", "42", "99"],
      ["--interval", "0"],
      ["--sweep-interval", "-1"],
      ["--timeout", "-1"],
      ["--max-query-errors", "1.5"],
      ["--stack", "--queued-stack"],
      ["--stack-prs", "1,2"],
      ["--queued-stack", "--stack-prs", "1,1"],
    ];
    for (const argv of invalid) {
      const harness = testRuntime(fakeReader());
      expect(await main(argv, harness.runtime)).toBe(64);
      expect(harness.stdout).toEqual([]);
      expect(harness.stderr.join("")).toContain("error:");
    }
  });
});

describe("rendering", () => {
  const context = {
    owner: "owner",
    repo: "repo",
    number: parsePrNumber(1),
  };
  const status = {
    schemaVersion: 1,
    sequence: 1,
    observedAt: "2026-07-26T00:00:00.000Z",
    mode: "single",
    kind: "STATUS",
    terminal: true,
    exitCode: 0,
    reason: "status-only",
    rows: [
      {
        kind: "merged",
        context,
        facts: {
          context,
          mergeable: "MERGEABLE",
          mergeStateStatus: "CLEAN",
          reviewDecision: "APPROVED",
          headRefOid: "head",
          headRefName: "feature",
          baseRefName: "main",
          state: "MERGED",
          mergedAt: "now",
          isDraft: false,
        },
      },
    ],
  } satisfies WatcherVerdict;

  it("emits compact valid JSON by default", () => {
    const rendered = renderJson(status);
    expect(rendered.endsWith("\n")).toBe(true);
    expect(JSON.parse(rendered)).toEqual(status);
  });

  it("renders the Markdown table from the same verdict only", () => {
    const rendered = renderPretty(status);
    expect(rendered).toContain("| PR | CI | Review | Merge |");
    expect(rendered).toContain(
      "| [#1](https://github.com/owner/repo/pull/1) | \u2014 | \u2014 | ✅ merged |"
    );
  });
});

describe("main", () => {
  it("returns EX_USAGE 64 and writes usage errors only to stderr", async () => {
    const harness = testRuntime(fakeReader());
    expect(await main(["--interval", "0"], harness.runtime)).toBe(64);
    expect(harness.stdout).toEqual([]);
    expect(harness.stderr.join("")).toContain(
      "option '--interval <seconds>' argument '0' is invalid"
    );
  });

  it("bypasses the queue machine for queued-stack status-only", async () => {
    const reader = fakeReader();
    const harness = testRuntime(reader);
    const code = await main(
      [
        "--owner",
        "owner",
        "--repo",
        "repo",
        "--queued-stack",
        "--stack-prs",
        "1",
        "--status-only",
      ],
      harness.runtime
    );
    expect(code).toBe(0);
    expect(harness.stdout).toHaveLength(1);
    const verdict: unknown = JSON.parse(harness.stdout[0]);
    expect(verdict).toMatchObject({
      kind: "STATUS",
      terminal: true,
      exitCode: 0,
      mode: "queued-stack",
    });
    expect(harness.stdout[0]).not.toContain('"kind":"QUEUE"');
  });

  it("returns exit 4 for a hidden GitHub-side CI refusal", async () => {
    const reader = fakeReader({
      facts: { mergeStateStatus: "BLOCKED" },
      fastPath: { kind: "checks", checks: [passingCheck()] },
      commitRollups: [{ oid: "head", state: "FAILURE" }],
    });
    const harness = testRuntime(reader);
    const code = await main(
      ["--owner", "owner", "--repo", "repo", "--pr", "1"],
      harness.runtime
    );
    expect(code).toBe(4);
    expect(harness.stdout).toHaveLength(1);
    expect(JSON.parse(harness.stdout[0])).toMatchObject({
      kind: "BLOCKER",
      exitCode: 4,
      blocker: {
        kind: "failing-checks",
        ci: { kind: "ci-github-rejected" },
      },
    });
  });

  it("watches a positional PR argument identically to --pr", async () => {
    const reader = fakeReader({
      facts: { mergeStateStatus: "CLEAN", reviewDecision: "APPROVED" },
      fastPath: { kind: "checks", checks: [passingCheck()] },
    });
    const harness = testRuntime(reader);
    const code = await main(
      ["--owner", "owner", "--repo", "repo", "17"],
      harness.runtime
    );
    expect(code).toBe(0);
    expect(harness.stdout).toHaveLength(1);
    expect(JSON.parse(harness.stdout[0])).toMatchObject({
      kind: "READY",
      exitCode: 0,
      scope: { kind: "single", pr: { context: { number: 17 } } },
    });
  });

  it("shows help without touching the reader", async () => {
    const reader = fakeReader();
    const harness = testRuntime(reader);
    expect(await main(["--help"], harness.runtime)).toBe(0);
    expect(harness.stdout.join("")).toContain("JSON (NDJSON while polling)");
    expect(reader.calls).toEqual([]);
  });

  it("refuses silent READY exit 0 and flags blocked_unobservable_checks when external checks are unobservable on a BLOCKED or UNKNOWN PR", async () => {
    for (const mergeStateStatus of ["BLOCKED", "UNKNOWN"] as const) {
      const base = fakeReader({
        facts: { mergeStateStatus, reviewDecision: "APPROVED" },
        fastPath: { kind: "checks", checks: [passingCheck("unit")] },
        commitRollups: [{ oid: "head", state: "SUCCESS" }],
      });
      const reader: GitHubReader & {
        hasUnobservableExternalChecks(pr: ReturnType<typeof parsePrNumber>): boolean;
        anyUnobservableExternalChecks(): boolean;
      } = {
        ...base,
        hasUnobservableExternalChecks: () => true,
        anyUnobservableExternalChecks: () => true,
      };

      const jsonHarness = testRuntime(reader);
      const code = await main(
        ["--owner", "owner", "--repo", "repo", "--pr", "1"],
        jsonHarness.runtime
      );
      expect(code).toBe(4);
      expect(jsonHarness.stdout).toHaveLength(1);
      expect(JSON.parse(jsonHarness.stdout[0])).toMatchObject({
        kind: "READY",
        exitCode: 4,
        external_checks_unobservable: true,
        blocked_unobservable_checks: true,
      });

      const prettyHarness = testRuntime(reader);
      const prettyCode = await main(
        ["--owner", "owner", "--repo", "repo", "--pr", "1", "--pretty"],
        prettyHarness.runtime
      );
      expect(prettyCode).toBe(4);
      expect(prettyHarness.stdout.join("")).toContain(
        "BLOCKER: external checks were unobservable"
      );
    }
  });

  it("annotates external_checks_unobservable on confirmed CLEAN PRs without failing exitCode", async () => {
    const base = fakeReader({
      facts: { mergeStateStatus: "CLEAN", reviewDecision: "APPROVED" },
      fastPath: { kind: "checks", checks: [passingCheck("unit")] },
      commitRollups: [{ oid: "head", state: "SUCCESS" }],
    });
    const reader: GitHubReader & {
      hasUnobservableExternalChecks(pr: ReturnType<typeof parsePrNumber>): boolean;
      anyUnobservableExternalChecks(): boolean;
    } = {
      ...base,
      hasUnobservableExternalChecks: () => true,
      anyUnobservableExternalChecks: () => true,
    };

    const jsonHarness = testRuntime(reader);
    const code = await main(
      ["--owner", "owner", "--repo", "repo", "--pr", "1"],
      jsonHarness.runtime
    );
    expect(code).toBe(0);
    const parsed = JSON.parse(jsonHarness.stdout[0]);
    expect(parsed.external_checks_unobservable).toBe(true);
    expect(parsed.blocked_unobservable_checks).toBeUndefined();

    const prettyHarness = testRuntime(reader);
    expect(
      await main(
        ["--owner", "owner", "--repo", "repo", "--pr", "1", "--pretty"],
        prettyHarness.runtime
      )
    ).toBe(0);
    expect(prettyHarness.stdout.join("")).toContain(
      "WARNING: external checks were unobservable"
    );
  });

  it("emits external_review_degraded JSON and pretty warning banner when review bots hit usage limits", async () => {
    const base = fakeReader({
      facts: { mergeStateStatus: "CLEAN", reviewDecision: "APPROVED" },
      fastPath: { kind: "checks", checks: [passingCheck("unit")] },
      commitRollups: [{ oid: "head", state: "SUCCESS" }],
    });
    const reader: GitHubReader & {
      hasUnobservableExternalChecks(pr: ReturnType<typeof parsePrNumber>): boolean;
      anyUnobservableExternalChecks(): boolean;
      getDegradedExternalReviews(pr: ReturnType<typeof parsePrNumber>): readonly string[];
      anyDegradedExternalReviews(): boolean;
      getAllDegradedExternalReviewReasons(): readonly string[];
    } = {
      ...base,
      hasUnobservableExternalChecks: () => true,
      anyUnobservableExternalChecks: () => true,
      getDegradedExternalReviews: () => ["cursor[bot]: Bugbot couldn't run - usage limit reached"],
      anyDegradedExternalReviews: () => true,
      getAllDegradedExternalReviewReasons: () => ["cursor[bot]: Bugbot couldn't run - usage limit reached"],
    };

    const jsonHarness = testRuntime(reader);
    expect(
      await main(["--owner", "owner", "--repo", "repo", "--pr", "1"], jsonHarness.runtime)
    ).toBe(0);
    const parsed = JSON.parse(jsonHarness.stdout[0]);
    expect(parsed.external_checks_unobservable).toBe(true);
    expect(parsed.external_review_degraded).toBe(true);
    expect(parsed.external_review_degraded_reasons).toEqual([
      "cursor[bot]: Bugbot couldn't run - usage limit reached",
    ]);

    const prettyHarness = testRuntime(reader);
    expect(
      await main(["--owner", "owner", "--repo", "repo", "--pr", "1", "--pretty"], prettyHarness.runtime)
    ).toBe(0);
    const prettyOut = prettyHarness.stdout.join("");
    expect(prettyOut).toContain("WARNING: external checks were unobservable");
    expect(prettyOut).toContain("WARNING: external review bot degraded");
  });
});

