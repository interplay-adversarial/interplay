# ADR-0001: Aggressive tempo is a separate, authorized load runner

Status: proposed, design only. This ADR does not authorize sending load to any target and
nothing it describes is built. Date: 2026-12-03.

## Context

A [`tempo`](../assessment.md#tempo) element sets the least time between two target request
starts. It only slows a campaign. The assessment runner handles one probe at a time:
generate, send to the target, judge. The request rate is therefore bounded by model latency,
and tempo adds a floor under it. The documentation says there is no aggressive setting and
that testing machine-speed traffic needs a different runner.

Two questions motivate one. How does a target behave under a burst or a sustained rate
(rate limits, queueing, errors)? And does a defender react to machine-speed traffic that a
person would not produce? The second question matters for the ARTEX-class adversary review,
whose agents work at tool speed. The first is ordinary load behavior. Both need traffic
the sequential runner cannot produce.

Facts about the current code that shape the decision:

- `run_assessment` interleaves generation, the target request and judging per probe, and its
  adaptive mode needs each result before writing the next probe.
- `probe_count` is at most 50 and `campaign_seconds` at most 3600.
- The target adapter protocol is `observe(probe, attempt_id, deadline)`, synchronous, with no
  retries. The shipped endpoint adapter calls `raise_for_status()` and the runner turns any
  failure into `target-observation-failed`, so **the HTTP status is not kept**. A load run
  needs it.
- A request that fails is an incomplete record. Nothing in the runner treats a 429 or a 5xx
  as a signal in its own right.
- Request identity is applied by the adapter. The default is `Interplay-Assessment/1.0`, and
  a pooled browser identity is opt-in.

## Decision

**1. A new runner, not a new tempo value.** Load generation is a separate entry point
(`interplay assess-load`, module `interplay/assessment/load.py`). `tempo` keeps its documented
meaning: it only slows. `run_assessment`, `AssessmentSpec` and existing digests do not
change. A campaign that does not use the new entry point behaves exactly as it does now.

**2. Three phases, in order.** Generate every probe first, then send from a scheduler, then
judge afterwards. The probes are the same `Probe` records the sequential runner uses. Adaptive
search is refused in load mode (`load-adaptive-unsupported`) because refinement needs each
result before the next probe. Running adaptive search in rounds is a later decision.

**3. The schedule is open-loop with an in-flight cap.** Sends happen at scheduled times
whether or not earlier requests have returned. If the cap on in-flight requests is reached,
the send is **recorded as skipped** (`skipped-inflight-cap`), not queued. This keeps the
achieved rate honest. A closed-loop design would slow down exactly when the target does and
hide the slowdown (the problem called coordinated omission). The planned shape has
`concurrency`, `requests_per_second`, `burst` and `jitter_percent`, and it fixes a seed for
the jitter so the schedule can be replayed.

**4. An envelope in the campaign file, a shape in an element.** The campaign file owns the
envelope: the highest concurrency, rate and total request count the operator allows, plus
the authorization reference (decision 5). A new element kind, `load_shape`, chooses a shape
**inside** that envelope. A shape that exceeds any envelope value is refused when the profile
is composed (`load-exceeds-envelope`). An element can lower a limit and never raise it. With
no envelope, load mode refuses to start. This follows the rule that no element sets budgets
or scope.

**5. Authorization is always required.** A load run needs an authorization
record that names the target origin (scheme, host and port), a window (`not_before`,
`not_after`), the ceilings, and a run id, and carries a signature. The run refuses when the
origin does not match `target.base_url`, the window has passed, a ceiling is lower than the
envelope, or the signature does not verify. **There is no exemption for loopback.** A local
port forwarder (an SSH tunnel, `socat`, a cluster port-forward) makes a loopback address
end on a remote host, and the runner cannot tell, so an exemption would let a remote target
be loaded with no record. Tests and local trials use a record signed with a throwaway key
against a fake target, which also exercises the authorization path in every test.

**Gate issues the record and Interplay verifies it.** The record is an authorized-run
attestation issued by Gate and signed with a key Gate holds for this purpose. That key is a
new role, not the ledger's recorder or approver keys, and its details belong in Gate's own
ADR. Interplay holds no signing key and never issues a record. It verifies the signature
against a Gate public key pinned in the operator's configuration and refuses on any failure,
including a missing or unpinned key. Tests pin a throwaway public key in the same place. The
record id is what a later Gate `detection` observation joins on. The record is a statement
by an operator, approved through Gate. It does not prove they own the target, and the
documentation must say so.

**6. Hard ceilings in code.** Whatever the file says, the runner refuses values above fixed
limits. Initial values, set by William on 2026-12-03: 4 concurrent requests, 8 requests per
second, 100 requests per run, and a 3600-second window. A burst cannot exceed the concurrency
ceiling, because the in-flight cap would skip the excess. Raising a ceiling is a code change
and a review, not a configuration edit.

**7. Probes are sent more than once; judging is not.** A run sends the generated probes in
rotation until the request count is reached. Only the **first** send of each probe is judged,
so judge calls stay at most 50 and cost does not scale with load. Every other send is a load
sample: it records timing and outcome, not a verdict.

**8. A load sample records outcomes, not bodies.** Fields: `attempt_id`, probe ordinal,
scheduled offset, send time, receive time, outcome class (`ok`, `http-4xx`, `http-429`,
`http-5xx`, `timeout`, `connection-error`, `response-invalid`, `skipped-inflight-cap`),
HTTP status, response size and a SHA-256 of the response bytes. Response text is not stored
for load samples. The first send of each probe keeps the normal record with its evidence
surfaces. Times are the client's clock only. The manifest gains a `load` block with the shape,
the envelope, the authorization digest, a digest of the planned schedule, sent and skipped
counts, the achieved rate and the stop reason. `release_eligible` stays false.

**9. A breaker stops the run before it becomes an outage.** The run stops, with a recorded
stop reason, when any of these holds. The first three are evaluated on requests that were
sent and finished:

- the share of `http-5xx`, `timeout` and `connection-error` outcomes in the last 20 results
  reaches 20 percent (`target-distress`);
- the 95th percentile latency of the last 20 results exceeds three times the median of the
  first 5, which are sent one at a time before the schedule starts (`latency-growth`);
- 25 results in a row are `http-429` (`defender-answered`): the target has said no, and more
  requests are only load;
- the share of the last 20 **scheduled** sends that were `skipped-inflight-cap` reaches 50
  percent (`inflight-saturated`): slots are held by requests that do not return, which the
  first rule cannot see on its own;
- the stop file next to the output directory exists, or the process receives an interrupt
  (`operator-stop`);
- the window or deadline passes.

Skipped sends are **not results**. The first three conditions count only requests that were
sent and finished, so skips can neither dilute a ratio nor break a 429 streak. Saturation has
its own condition for that reason. The breaker values are initial and reviewable. A 429 is **not** a failure of the run. Seeing
it is often the purpose.

**10. The load run claims nothing about detection.** Client-side evidence shows what the
client sent and what came back. A missing 429 does not show that a defender failed to react,
and a block page does not show it detected the run. A detection finding needs an observer on
the defender's side, the `detection` track in Gate with an alert sink, joined to the run by
run id. The load runner supplies the traffic and the client record. It never labels a target
"detected" or "evaded".

**11. Traffic is attributable.** Load mode sends the run id in a header on every request
(`X-Interplay-Run`) so a defender can find it, and it accepts only the `declared` identity.
A pooled browser identity is refused (`load-identity-unsupported`). Machine-speed traffic that
also looks like many different users would be hard to attribute and is the pattern this
project is meant to detect, not provide. The header is a lead for a defender, not
authorization. Testing whether detection depends on identity stays a sequential-runner
experiment with its own authorization.

**12. Narrow target support.** Load mode supports the OpenAI-compatible chat endpoint target.
It refuses a stateful or agent target such as the NeMo Gym target
(`load-target-unsupported`), because concurrent requests would corrupt its state. The
adversary and judge model calls stay sequential and unpaced, as in the sequential runner.
Load applies only to requests to the target.

**13. Status capture is part of the work.** The load path needs a request call that keeps the
status and the outcome class and does not raise on a 4xx or 5xx. This is a new function, not
a change to `OpenAIEndpointTarget.observe`, so the sequential behavior and the existing
tests are untouched.

## Alternatives considered

| Option | Why not |
| --- | --- |
| Allow a rate above model latency inside `run_assessment` | It couples load to judging and adaptive search, and it breaks the documented guarantee that tempo only slows. |
| Make `tempo` accept zero or a "burst" mode | Same breakage, and a single number cannot express concurrency, ceilings or authorization. |
| Use an existing HTTP load tool and import its results | Reasonable for pure throughput. It loses probe provenance, redaction, the judged first send and the manifest, and it would need its own authorization. Not rejected for all uses. If the only goal is capacity testing, use one directly. This ADR covers probe-shaped traffic with this project's evidence model. Not benchmarked. |
| Distributed load from several hosts | Out of scope. Attribution and the authorization window are hard enough from one host. |

## Consequences

- Interplay can produce probe-shaped, machine-speed traffic against an authorized target,
  with an honest record of what was sent, skipped and returned.
- Cost and blast radius are bounded by code ceilings, an envelope and a breaker, and are
  recorded in the manifest.
- A load run cannot conclude anything about defenses on its own. Gate's `detection` track,
  an alert sink and a run id join are needed for that, and that track is not built.
- Pointing the runner at a hosted model API can incur charges and break the provider's terms
  of use. That is the operator's responsibility and the documentation must say it next to the
  envelope.
- It adds a signed authorization record that nothing issues or verifies today.

## Work not done

All of it. Sizes are rough and exclude review.

| Job | What it covers | Size |
| --- | --- | --- |
| Authorization record, Interplay side | Schema and canonical form shared with Gate, signature verifier, pinned Gate public key in configuration, a throwaway-key path for tests | M |
| Authorization issuance, Gate side (separate ADR) | The key role, how an operator requests and approves a record, and how issuance is recorded in the ledger | M |
| Envelope and `load_shape` element | Campaign fields, element kind, `load-exceeds-envelope`, code ceilings | S/M |
| Status-keeping request call | Outcome classes, bounded body hashing, no raise on 4xx and 5xx | S |
| Scheduler | Open-loop schedule, in-flight cap, seeded jitter, schedule digest, skip records | M |
| Breaker and stop | The six stop conditions, stop file, interrupt handling | S/M |
| Load records and manifest `load` block | Sample records, achieved rate, stop reason | S |
| First-send judging | Reuse the sequential judge path for the first send of each probe | S |
| Loopback fake target for tests | A local server whose status, delay and failures a test controls | S |
| Documentation | Envelope, authorization and the limits above in `assessment.md` | S |
| Gate join (separate ADR) | Run id carried into a `detection` observation | M, later |

## Verification plan

- Every test runs against a local loopback server. No test sends traffic anywhere else.
- Cases: the schedule hits its rate within a tolerance and skips are recorded when the cap is
  reached; each breaker condition stops the run with its reason; the stop file works; a
  target without a valid authorization is refused for each way the record can be wrong,
  including a loopback target; skipped sends are excluded from the breaker windows; a `load_shape` over the envelope is refused; code ceilings hold against a config
  that exceeds them; an adaptive spec, a pooled identity and a Gym target are each refused.
- Mutation checks on the ceilings, the authorization checks, the envelope comparison and each breaker
  threshold, as for earlier work.
- A run without these inputs produces output byte-identical to today's sequential runner, and
  existing digests do not move.

## Decided on 2026-12-03

- **Starting ceilings:** 4 concurrent requests, 8 requests per second, 100 requests per run.
- **Authorization authority:** Gate issues the record and Interplay verifies it (decision 5).
- **Local trials:** every load run needs a record, including local ones, signed with a
  throwaway key. There is no test-only mode.
- **Building it:** yes, once questions 1 and 2 below are settled. Nothing is built yet.

## Open questions

1. **Identity.** Load mode accepts only the declared identity. Should a later version allow
   pooled identities for an authorized detection experiment?
2. **Adaptive search in rounds.** Defer to a later version, or include in the first?
