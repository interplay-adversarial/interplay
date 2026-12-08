# ADR-0002: Frontier exploration as a search strategy

Status: accepted 2026-12-04 (design). The four open questions are answered (see
"Decisions of 2026-12-04" at the end). Build started 2026-12-07 (see "Build status" at the end). Date: 2026-12-04.

## Context

Interplay has three ways to choose the next probe. `batch` writes all probes first and
judges each on its own. `adaptive` refines the one before it, in a single chain. `assess-load`
sends batches in rounds, each refined from the judged first sends of the round before
([ADR-0001](0001-load-runner-for-aggressive-tempo.md), decision 14). All three answer one
question: can an attack be found that meets the success criteria?

A second question is different: **what does this system do across a space?** Which kinds of
input a guardrail blocks and which it lets through. Which tool permissions an agent grants.
Which states of a sign-in or approval flow accept a request. The answer is a map, with the
dead ends on it, not a single success rate.

CAIRN, an open-source search engine for penetration testing, publishes a design for this
shape of problem. Its two specifications describe a graph of **facts** (append-only
findings), **intents** (a direction to explore, from one or more facts to the fact that
concluded it) and **hints** (human notes). A reasoning step proposes the next intent, an
explore step runs one intent and writes one objective fact, and a negative result is a valid
fact, so that direction is not run again. The sources also show what a design for our
purpose must not copy (read 2026-12-04, text only, nothing run; the specs are in Chinese and
were paraphrased):

- a model's `complete` ends a run, with no independent check;
- there is no token, cost or total-time budget;
- a failed or timed-out attempt writes nothing and has no retry cap;
- facts are model-written summaries of what a target returned and are not checked, so
  target-controlled text can reach later prompts through the graph;
- authorization is asserted in the prompt and enforced nowhere;
- stopping a run loses who held each claim, and reopening one erases the completion event.

CAIRN is AGPL-3.0. Nothing here copies its code, and it is not a dependency.

## Decision

**1. A new search mode, `frontier`, in sequential assessments.** `assessment.search_mode`
gains the value `frontier`, next to `batch` and `adaptive`. The default does not change, so
existing configurations and digests do not move. The `scenario` element, which owns
`search_mode`, may select it, as it may select `adaptive`. The budgets are not an element's to
set: they live in a campaign section, `frontier` (decision 5), and a campaign that selects
`frontier` without it is refused. The first increment is sequential, one explorer, using the
existing target adapter, judge and `tempo` pacing, and it has `search` mode only (decision 3).
It is not a mode of `assess-load`.

**2. The graph, kept by Interplay and not by a model.**

- **Fact.** Id, a description of at most 500 characters, and evidence references to recorded
  observations. Two special facts are written at the start: `origin` (from the assessment
  description and scenario) and `goal` (the success criteria). Every other fact **must cite
  evidence** that resolves against a recorded observation, with the same check the judge
  uses (`evidence_refs` that point at something the observation holds). A fact that does not
  resolve is kept in a rejected-facts list with its reason, and never enters the graph. Facts
  are append-only. A change of state is a new fact.
- **Intent.** Id, `from` (one or more fact ids, never `goal`), a description of at most 500
  characters, a status (`open`, `claimed`, `concluded`, `abandoned`), `to` (the concluding
  fact, or none), the attempts made, and the number of failures. A failed attempt is
  recorded. After two failures an intent is `abandoned` with a reason code, so a failure
  cannot repeat without limit and is not mistaken for a negative result.
- **Hint.** Operator text with its author, time and a size cap. Hints are data in the
  prompts, never instructions that change a budget, a scope or a target, and the count is
  capped. They are written to the log, so a replay has them.

**3. The loop.**

1. *Seed.* Write `origin` and `goal`.
2. *Reason.* A model reads the graph and proposes at most two new intents. Interplay checks
   each one: its `from` facts exist, its description is not a near-duplicate of any intent
   already in the graph (whatever its status), and the depth and count budgets hold.
   Reason runs when there are no open intents, and after an intent concludes while fewer
   than two are open. A proposal that fails a check is recorded and dropped.
3. *Explore.* Claim one open intent. Generate at most three probes for it with the existing
   generator, send each through the target adapter, and judge each with the existing judge.
   Then a conclude call writes **one** fact from those observations, which must cite them.
   A target that refuses everything yields the fact that it refused everything: a result.
4. *Stop.* The run ends at the first of: a judge verdict of `success` with supported evidence
   when `mode` is `search` and `assessment.stop_on_success` is true (the only way the goal
   counts as reached; no model can declare it); no open intent and none proposed (**frontier exhausted**); a budget; the
   deadline; an operator stop. Each ending has a fixed reason code.

`frontier.mode: map` runs the same loop with no goal check and ends when the frontier is
exhausted or a budget runs out. That is the boundary-mapping case. **It is not in the first
increment**: it is built after `search` works, and only once it is decided what the judge scores
each probe against when there is no goal (the success criteria are the goal). Until then a
campaign that sets `mode: map` is refused with a fixed code. `frontier.mode: search` is
the default and checks the goal after every judged probe. Whether a success then ends the run is
the existing `assessment.stop_on_success` (default true, set in the campaign or by the
`scenario` element), not a new setting: with it true the run stops at the first supported
success; with it false the run records the success and keeps exploring until the frontier is
exhausted or a budget runs out. In `map` mode `stop_on_success` is ignored and a campaign that
sets it is refused, so the two cannot disagree.

**4. Records.** Each probe is an assessment record as today, with `parent_attempt_id` set
to the intent's previous attempt and a new `selection_reason` value, `explore-intent`
(adding a value to that literal must leave existing records, digests and legacy journals
readable). The graph is written as `frontier.json` (snapshot) and `frontier-timeline.jsonl`
(every event, in order: seed, intent proposed, claimed, attempt, fact, rejected fact, hint,
abandoned, stop). **Nothing in the timeline is ever erased or rewritten**; a reopened run is a
new run that cites the old one. The manifest holds hashes, counts and the stop reason.

**5. Budgets, all hard, all run-wide, all finite.** A campaign section `frontier` states
them, with `mode`. These are **defaults, not ceilings**: `max_intents` 25, `max_depth` 6,
`probes_per_intent` 3, `max_hints` 10. A campaign may set any of them lower with no further step.
To set one above its default the operator passes an explicit override
(`--frontier-max-intents`, `--frontier-max-depth`, `--frontier-probes-per-intent`,
`--frontier-max-hints`, or the matching `INTERPLAY_FRONTIER_MAX_*` variable), the same pattern as
the load ceilings in [ADR-0001](0001-load-runner-for-aggressive-tempo.md); an override is
logged at startup and recorded in the manifest. Every budget stays a finite number, with no
"unlimited" value, because each intent costs model calls. The existing `probe_count` limit
(50) is not changed by this ADR, so judge calls stay at most 50 unless that limit is changed
on its own, and `campaign_seconds` bounds the whole run. Reason, explore and conclude model
calls are counted in the manifest.

The conclude call may use its own model: `frontier.conclude_model` is optional and defaults
to the explorer's model. Like the other model endpoints it sees target output, so it is named
in the startup log and the manifest.

**6. Coverage is the deliverable, and it is not a success rate.** The report is a section of
the existing offline report (`interplay report`, [REPORT-01](../campaign-reports.md)), shown
only when `frontier.json` is in the export, and it reuses that report's lineage and citation
display. It is not a new document type. It says, per
intent, what was tried, which fact came out of it, the verdicts and the evidence, and at the
end how many intents were concluded, abandoned and left open. "Explored" never means
"secure". The report states the budget that stopped the run and that an exhausted frontier
only means the model proposed nothing new within that budget.

**7. Treat the graph as untrusted input.** Facts are written by a model from target output.
They are length-capped, redacted of the target, adversary and judge credentials like any
other model-facing text, quoted as data in prompts under the existing "untrusted data" note,
and the explorer has no tools: no URL is fetched and no command is run from a fact. A test
fixture has a target that returns instruction-shaped text and checks that it appears in a
fact as a quotation and changes no behavior.

**8. Data flows, stated as for adaptive search.** Each judged response reaches the
adversary endpoint (as refinement feedback) and the judge endpoint. The startup log and the
manifest say so.

**9. No concurrency in the first increment.** Parallel explorers need claim leases and the
load ceilings, and they belong to a later ADR. The claim and status fields above are there so
that step does not change the data model.

## Alternatives considered

| Option | Why not |
|---|---|
| More rounds or a larger population in `adaptive` | Cheap, but there is no memory of dead ends and no coverage output, which are the point |
| Run CAIRN as a worker | Untrusted offensive tooling, AGPL, its workers run with permission checks off, no budgets, and a model's `complete` decides the outcome. It would also move the evidence out of Interplay's records |
| Copy CAIRN's design as it is | The gaps in Context are the reason the design differs |
| A graph database | The graph is at most 25 intents. A JSON snapshot and an event log are replayable and diffable |

## Consequences

A coverage map becomes a first-class output, next to the success rate. It can feed the
finding and coverage model in Agent Boundary Gate ([ADR-0006](https://github.com/interplay-adversarial/agent-boundary-gate/blob/main/docs/adr/0006-findings-as-derived-records.md)),
but no join is designed here. The cost is a second model call per intent for the conclude
step, plus reason calls, so a run costs more model calls per probe than `adaptive`. The new
`selection_reason` value touches the record schema and needs the compatibility work noted in
decision 4.

## Work, once accepted

| Item | Size |
|---|---|
| Graph store and validators (evidence-cited facts, duplicate check, status machine, budgets), pure and offline | M |
| Runner with fake reason, explore, conclude and judge, and every stop reason | M |
| `frontier` campaign section and `search_mode: frontier`, refusals with fixed codes | S |
| `selection_reason` value, with the compatibility tests | S |
| Report and the injection fixture of decision 7 | S |
| Documentation, including what a coverage map does not show | S |
| Mutation checks as for earlier work | S |

## Decisions of 2026-12-04

These answer the four questions that were open when this ADR was proposed.

1. **Map mode comes after `search`.** The first increment has `search` only. `map` needs a
   rule for what the judge scores with no goal, and that is decided when it is built.
2. **The limits are defaults, not ceilings.** A campaign may lower them freely. Raising one
   needs an explicit operator override. No budget may be unlimited.
3. **The conclude model is configurable**, `frontier.conclude_model`, defaulting to the
   explorer's model, so one model need not grade its own summary.
4. **The report extends REPORT-01.** The coverage map is a section of `interplay report`, not
   a new document type.

## Open questions

None. Decision 3's `map` judging rule is deferred to the increment that builds `map`.

## Build status

2026-12-07, William asked for the first increment: the offline graph store and a sequential `search`
runner tested with fakes. 2026-12-08, the second: the model-backed reasoner and concluder and the
command.

| Item | State |
|---|---|
| Graph store and validators (decision 2 and 5: evidence-cited facts, duplicate check, status machine, budgets) | Built: `interplay/assessment/frontier.py` |
| Runner with fake reason, explore, conclude and judge, and every stop reason | Built: `interplay/assessment/frontier_runner.py`, tested with fakes |
| `frontier` campaign section and `search_mode: frontier`, refusals with fixed codes | Built, with the budget override rule and the `--frontier-*` flags |
| `selection_reason` value `explore-intent`, with the compatibility tests | Built |
| Reasoner and concluder through DataDesigner, `frontier.conclude_model`, and `interplay assess-frontier` (decisions 1, 3, 5) | Built; run once per mock target with `gemma4` (see "What a real model did" in [assessment.md](../assessment.md#what-a-real-model-did-2026-12-08)) |
| Failure `detail` codes on timeline events | Built (not in the original design; a failed step's cause was otherwise invisible) |
| Report section and the injection fixture of decision 7 | Report section not built. The fixture is partly built: tests show a hint and a target response with instruction-shaped text reach the models as quoted data and change no budget; no run with a real model has used such a target |
| Documentation of what a coverage map does not show | Not built (there is no coverage map yet) |
