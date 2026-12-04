---
name: statechart
description: "Check a TLA+ model or a Lean 4 proof and draw it as Mermaid, or create an explicitly labeled unverified design sketch. For TLA+, checks rules with TLC and shows shortest bug paths. For Lean 4, draws lemma dependencies and proof trees in plain English, flagging unproven gaps, failing steps, native code, and custom axioms. Use for /statechart."
disable-model-invocation: true
---

# Statechart

The chart shows how a TLA+ system moves between states or how a Lean 4 theorem is proved, in the words of the operator who must decide whether the behavior or proof is right.

Choose one of two explicit modes before starting:

- **Mode 1 (Verified TLC model or Lean 4 proof).** Use whenever checking a real protocol, concurrency flow, code model, or Lean 4 theorem. Run `scripts/statechart` over `.tla` and `.cfg` files or a `.lean` file and `THEOREM`, then embed the checked Mermaid charts (`chart.mmd` for TLA+; `lemmas.mmd` and `proof.mmd` for Lean 4) and `report.md` into an Antigravity Brain Artifact.
- **Mode 2 (Unverified design sketch).** Use only when sketching an early idea before writing a spec. Write native Mermaid `stateDiagram-v2` (or `flowchart TD`) directly into the Brain Artifact, and label the artifact heading and body explicitly as an **Unverified Design Sketch**. Never present a Mode 2 sketch as checked or verified.

## Mode 1. Verified TLC model or Lean 4 proof

### Run the compiler

`scripts/statechart.ts` is TypeScript, so run it with a runtime that executes TypeScript. `scripts/statechart` is a POSIX launcher that selects Node 22.18 to 22.x, Node 23.6+, Bun 1.1.5+, or Deno 2.0+. On native Windows, run `node --disable-warning=ExperimentalWarning <skill dir>/scripts/statechart.ts` with a supported Node version.

The CLI auto-dispatches on the first positional argument.

#### TLA+ models

Work in a scratch folder outside the repo, such as `<appDataDir>/brain/<conversation-id>/scratch/` or a temporary directory. Write a TLA+ spec and its config, then run:

```sh
<skill dir>/scripts/statechart SPEC.tla [--config FILE] [--view FILE] [--out DIR]
```

The first TLA+ run installs TLC and Java via `mise` and requires network access. `--tactics` applies only to `.lean` files and exits 2 on `.tla` inputs.

#### Lean 4 proofs

Run against any `.lean` file pinned to Lean `v4.34.1` (or a standalone `.lean` file with no `lean-toolchain`):

```sh
<skill dir>/scripts/statechart FILE.lean THEOREM [--view FILE] [--tactics] [--out DIR]
```

- `THEOREM` accepts a full declaration name or a unique dotted suffix in `FILE.lean`. Unsafe declarations and non-theorem definitions exit 2.
- Pass `--out` to a scratch folder outside the repo, such as `<appDataDir>/brain/<conversation-id>/scratch/`, so generated charts stay out of your checkout. Without `--out`, output goes to `<short-theorem>-proof` beside `FILE.lean`. The folder must be new or empty.
- `--view FILE` applies a plain-English view module to `lemmas.mmd` and `proof.mmd`.
- `--tactics` adds raw Lean tactic lines back inside `proof.mmd` boxes for Lean authors. Without it, boxes show claims, new local assumptions, invoked lemmas, and proof outcomes, while `report.md` keeps the full hypotheses and tactic scripts.
- `--config` applies only to TLA+ specs and exits 2 on `.lean` inputs.
- Toolchain lookup checks `LEAN_SYSROOT`, then `lean` and `lake` on `PATH` from the package root, then a pinned `mise` `http:lean` install for `v4.34.1`. Every resolved binary must report `v4.34.1`; any other pin or binary version exits 2.
- Interactive runs call `lake setup-file` in place, which writes the gitignored `.lake/` folder and may create `lake-manifest.json` if the package has none. Copy the Lake package into a scratch folder first so `.lake/` stays out of your checkout.

### TLA+ workflow

#### Write the spec

- Write every rule the operator agrees to as an `INVARIANT` (or `PROPERTY`). Add state variables if a rule needs information not yet modeled. Never weaken a rule to make it hold.
- Write `Next` as a disjunction of named actions, such as `YouPressPlay \/ YouPressStop`, so TLC labels steps instead of naming every step `Next`.
- A terminal state with no step out fails `NoDeadlock`. When an `INVARIANT` or `PROPERTY` already uses the name `NoDeadlock`, the deadlock check is named `CHECK_DEADLOCK`. Add a self-loop action in `Next` for valid end states, such as `Done == phase \in {"paid", "failed"} /\ UNCHANGED vars`, and label it in `step()`.

#### Pick the TLA+ chart (`--view`)

Put operator-facing phrasing, phase grouping, colors, and chart title in a `--view` module:

- `state(vars)` controls chart shape. Return a string for a flat chart (`export const state = (v) => (v.paid ? "Paid" : "Paying");`), an array for nested parent states (`export const state = (v) => v.main.split(".");`), or a plain object for parallel regions (`export const state = (v) => ({ Playback: v.playback, Volume: v.volume });`). Keep variable names out of labels. In `vars`, TLA+ sequences are objects indexed from `1` (`v.pc[1]`), and sets are arrays.
- `step(action, from, to)` returns an arrow label in the operator's words (for example `"you press play"` or `"the connect fails"`), hiding code and TLA+ action names. Matching labels merge into one arrow. End conditional steps with bracketed conditions (`"you press play [while the file loads]"`), except in regions charts where the compiler already annotates other-region conditions.
- `group(vars)` returns a phase name mapped by `colors` (`blue`, `orange`, `purple`, `yellow`, `teal`, `tan`, or `pink`). Mixed groups behind one chart state leave it uncolored.
- `title` sets the Mermaid chart title string.

Keep `state()`, `group()`, and `step()` pure functions of their arguments because the compiler caches answers once per state or step. Steps staying inside one chart label are not drawn; split the label if that self-step matters.

Aim for about 20 arrows or fewer. Merge equivalent labels first, while preserving every bug-path state and never merging states that break different rules. If the chart stays too busy, return `null` from `step()` to hide noisy steps while obeying four constraints: keep every chart state reachable from a start state, keep at least one outgoing arrow for states that can step, hide all or none of an arrow's steps, and list hidden steps in the handoff.

#### Read the TLA+ report

- States breaking a rule get class `breaks` (all underlying model states break it) or `mayBreak` (some break it), shown in the Legend. In regions charts, a region state gets marked when every combination with it can break a rule, or when a combination breaks a rule and none of its states is marked yet.
- TLC explores past invariant-breaking states unless bounded by small constants, `CONSTRAINT`, or `ACTION_CONSTRAINT`. Past a constraint, TLC checks rules in the immediate next state without exploring further or checking deadlock there.
- With `VIEW` or `SYMMETRY`, TLC collapses equivalent states onto representatives, so arrows can point to a representative state instead of the concrete successor. `report.md` notes this.
- The compiler checks all rules with one worker, then iteratively removes each failing invariant and reruns (capped at 100,000 distinct states after the first break) to uncover further breaks. Rules omitted when a run hits that cap or errors appear under `Rules not checked`.
- `tlc.out` captures TLC's output on the original config, and `tlc-RULE.out` holds traces for broken properties or bugs outside the chart. Running Java with `-XX:+UseParallelGC` avoids a duplicate startup warning line.

### Lean 4 workflow

One command elaborates `FILE.lean` once and writes up to four files into `--out`:

- `lemmas.mmd`: Angle 1 theorem dependency flowchart (`flowchart TD`), capped at 60 nodes. By default, each lemma leads with its docstring summary (clipped on word or clause boundaries) above its short name, and the legend notes `Arrows mean uses`. Solid edges cross compiler auxiliaries only. Dotted `via def` edges cross user definitions, opaques, or inductives. Thick edges trace shortest unproven paths.
- `proof.mmd`: Angle 2 proof tree (`flowchart TD`), written when the theorem has tactic steps and capped at 40 blocks. By default, boxes omit type and binder preambles, omit raw tactic scripts, translate standard Lean case tags (`mp`, `mpr`, `inl`, `inr`, `zero`, `succ`, `nil`, `cons`, `true`, `false`) into plain English, strip repeated parent prefixes like `mp.` from nested splits, and show claims, new local assumptions, invoked lemmas, and outcomes (`Proven`, `Unproven gap (sorry)`, `Failing step`, `Depends on unproven gap`). Pass `--tactics` to show raw tactic lines inside boxes.
- `report.md`: Audit verdict, shortest unproven paths, full axiom list, untruncated hypotheses, goals, and tactic scripts per block, lemma statements, and Lean diagnostics scoped to the target theorem.
- `facts.json`: Versioned JSON (`format: 1`) written by `scripts/lean/Extract.lean`.

#### Write a Lean `--view` for non-math readers

For an operator who is not a Lean author, lead with the plain-English `lemmas.mmd` chart and treat `proof.mmd` as an optional drill-down. Put plain-English titles, claim summaries, group names, and branch descriptions in a `--view FILE` module:

- `title`: a string, or `{ lemmas?: string, proof?: string }`.
- `lemma(info)`: returns a plain-English string, `{ label, group?, hide? }`, `null` (to hide a clean low-level plumbing lemma), or `undefined`.
- `group(info)`: returns a plain-English subgraph title (replacing raw module names), `null`, or `undefined`.
- `branch(info)`: returns a plain-English string or `{ label, detail? }` for a proof-tree node. `info` carries stable `id` (`"root"`, `"root.0"`, ...), `goal`, `newHyps`, `tactics`, `lemmas`, `status`, `caseTag`, `rawCaseTag`, `depth`, `isRoot`, `isLeaf`, and `times`. When `times > 1` folds branches with different goals, `info.goal` is `""` and `info.newHyps` is empty.
- `caseLabel(tag, info)`: returns a plain-English edge label for a split branch, or `undefined`.

Soundness rules enforced by the compiler:

- A view can never hide the target theorem, any node with `sorry`, any node with a failing step, any custom axiom, any native computation node, or any lemma that depends on an unproven gap or axiom. Attempting to hide one exits 2.
- A view can never change trust classes or turn an unproven branch green. Status classes, red or amber shapes, thick edges, and trust badges always come from Lean facts.
- When a view hides a clean supporting lemma, the compiler bridges transitive dependency edges across it, preserves all axioms so `checkAxioms` still agrees with `Lean.collectAxioms`, and notes the hidden count in both the chart legend and `report.md`. Say in the handoff which supporting lemmas the view hides.

#### Exit codes and trust boundary

- Exit `0`: closed proof resting on `propext`, `Classical.choice`, and `Quot.sound` at most.
- Exit `1`: audit finding (`sorry`, failing step in the target theorem, open goal, unchecked native code such as `native_decide` or `Lean.ofReduceBool`, or a custom axiom).
- Exit `2`: invalid arguments, bad `--view` export or soundness violation, unsupported Lean pin, `module`-header file, missing or ambiguous theorem, or a hard invariant failure (`checkAxioms` or `checkTree`).
- Exit `130` or `143`: `SIGINT` or `SIGTERM` stopped the run, killed the worker process group, and wrote nothing.

Because tactic extraction elaborates package code, Lean charts explain proofs and do not replace a standalone build or axiom verification gate.

### Embed in Brain Artifacts

For TLA+, the compiler draws full charts up to a 500-state budget (measured on the config as written). Above 500 states, `chart.mmd` draws only bug paths, or is omitted when no rules break while `report.md` still records the state count and verdicts.

Write `<appDataDir>/brain/<conversation-id>/statechart_<slug>.md` (`ArtifactMetadata` with `UserFacing: true` and `RequestFeedback: false`), embedding:

1. Header stating **Verified TLC Model** or **Verified Lean 4 Proof** with spec or theorem name, bounds or Lean pin, and rerun command.
2. The generated Mermaid charts inside `mermaid` fenced blocks: `chart.mmd` (`stateDiagram-v2`) for TLA+, or `lemmas.mmd` (`flowchart TD`) first with `proof.mmd` (`flowchart TD`) as an optional drill-down for Lean 4, so Antigravity's native Mermaid renderer displays them directly.
3. The verdict summary, full axiom list (for Lean 4), and shortest counterexample or unproven paths from `report.md`.

For optional standalone SVG export (when the user requests an SVG image or a large chart is hard to inspect inline), follow [`references/render.md`](references/render.md).

### Hand off

Link `[statechart_<slug>.md](file://<appDataDir>/brain/<conversation-id>/statechart_<slug>.md)` in chat and include the rerun command with a fresh `--out` directory.

- For TLA+, add one line for each bug naming the rule, the operator-facing sentence for that rule, and the numbered counterexample path from `report.md`. State what the model leaves out and any steps hidden by `--view`.
- For Lean 4, lead with the plain-English lemma chart `lemmas.mmd`, include `proof.mmd` as an optional drill-down, list each unproven path and exit verdict from `report.md`, and note any supporting lemmas hidden by `--view`.

When a TLA+ model describes code, replay every counterexample path against the real code as an automated test or live reproduction, one step per action. If a step cannot happen in code, assume the model drifted until proven otherwise.

## Mode 2. Unverified design sketch

When exploring an unverified design flow before writing a TLA+ spec, write `<appDataDir>/brain/<conversation-id>/statechart_<slug>.md` (`ArtifactMetadata` with `UserFacing: true` and `RequestFeedback: false`) using native Mermaid `stateDiagram-v2` (or `flowchart TD`):

1. Mark the artifact title and top banner explicitly as **Unverified Design Sketch (Not TLC-Checked)**.
2. Enumerate explicit states, legitimate and invalid transitions, triggers, timeouts, and failure or crash recovery paths.
3. Include a checklist noting error handling, illegitimate-to-steady-state reachability, and candidate tests or TLA+ invariants for promoting the sketch to Mode 1.
