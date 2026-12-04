# ADR-0001: Aggressive tempo is a separate, authorized load runner

Status: accepted for implementation on 2026-12-03, partly built (see "Built so far"). This
ADR does not authorize sending load to any target. The engine and the authorization verifier
exist, but nothing joins them and no command starts a run, so nothing can send load yet.
Date: 2026-12-03.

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
search is off by default and is refused unless the campaign turns it on
(`load-adaptive-unsupported`), because refinement needs each result before the next probe.
Decision 14 describes the opt-in, which runs in rounds.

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

**11. Every request carries run metadata, whatever the identity.** The runner adds two
headers to every load request: `X-Interplay-Run` with the run id, and
`X-Interplay-Authorization` with the id of the authorization record. Both are opaque random
identifiers. They carry no target, operator name, credential or configuration. The runner
sets them. No element or campaign setting can remove or change them. A defender who finds a
run can ask who issued the record and what it allowed. The headers are a lead for a defender,
not authorization.

The identity is `declared` by default (`Interplay-Assessment/1.0`). A **pooled** browser
identity is allowed only when the signed authorization record says `identity: pooled`;
otherwise the run is refused (`load-identity-not-authorized`). Pooled changes the user-agent
only. The metadata headers stay, so traffic is attributable on request in both cases. The
manifest records the identity kind, and for a pooled run the pool and seed.

This has a cost that must be stated wherever a pooled run is described. A defender rule that
keys on the metadata headers would see the run, and that defeats a detection experiment. Such
an experiment is meaningful only when the defender's rules under test do not use those
headers, and the finding must say whether that was attested. Without Gate's `detection` track
and an alert sink, a pooled run has no way to measure what the defender noticed, so a pooled
run is a rehearsal of traffic and not a detection result.

**12. Narrow target support.** Load mode supports the OpenAI-compatible chat endpoint target.
It refuses a stateful or agent target such as the NeMo Gym target
(`load-target-unsupported`), because concurrent requests would corrupt its state. The
adversary and judge model calls stay sequential and unpaced, as in the sequential runner.
Load applies only to requests to the target.

**13. Status capture is part of the work.** The load path needs a request call that keeps the
status and the outcome class and does not raise on a 4xx or 5xx. This is a new function, not
a change to `OpenAIEndpointTarget.observe`, so the sequential behavior and the existing
tests are untouched.

**14. Adaptive search in rounds is opt-in.** It is off by default. Only the campaign file's
envelope can turn it on, with `adaptive_rounds` (at most 5 as an initial ceiling in code, to
be reviewed). An element cannot enable it. When on:

- Each round generates a batch of probes, refined from the judged first sends of the previous
  round through the same feedback path as the sequential adaptive mode. It sends each probe on
  the schedule, then judges the first send of each.
- Total probes across all rounds stay at most 50, so judge calls stay at most 50.
- The ceilings, the authorization's request count and the breaker state span the whole run,
  not each round.
- The run ends as the sequential adaptive mode does (an inconclusive result, or a success when
  `stop_on_success` is set) or when the breaker, the stop file or the deadline says so.

The documentation must state these limits next to the setting:

1. Traffic is **not sustained**. There is an idle gap between rounds while the models refine
   and judge, so the rate over the whole run is lower than the shape's rate. The achieved
   rate is recorded per round and overall.
2. The schedule is **not fixed in advance**. Each round's schedule digest is computed when
   the round starts and chained to the previous one. Replaying a run needs its recorded
   probes, which are therefore part of the evidence.
3. **Cost grows with rounds**: every round adds generation and judge calls.
4. A defender that reacts between rounds changes what the next round contains. Results of an
   adaptive load run are not comparable with a non-adaptive run of the same shape.
5. The same stop and breaker rules apply, and a stop in any round ends the run.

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

Sizes are rough and exclude review. Rows marked built are described under "Built so far".

| Job | What it covers | Size |
| --- | --- | --- |
| Authorization verifier, Interplay side (built) | Record schema, canonical form, signature check, pinned-key file, the identity check; tests sign with a throwaway key | M |
| Shared vectors | Gate's signed valid and invalid records, copied into Interplay's tests with a digest | S, when Gate builds issuance |
| Authorization issuance, Gate side | [Gate ADR-0009](https://github.com/interplay-adversarial/agent-boundary-gate/blob/main/docs/adr/0009-run-authorization-records.md), accepted: key role, signer, `init`, `issue`, `check` and the ledger | M |
| Envelope and `load_shape` element | Campaign fields, element kind, `load-exceeds-envelope`, code ceilings | S/M |
| Status-keeping request call (built) | Outcome classes, bounded body hashing, no raise on 4xx and 5xx | S |
| Scheduler (built) | Open-loop schedule, in-flight cap, seeded jitter, schedule digest, skip records | M |
| Breaker and stop (built) | The six stop conditions, stop file, interrupt handling | S/M |
| Load records and manifest `load` block | Sample records, achieved rate, stop reason | S |
| First-send judging | Reuse the sequential judge path for the first send of each probe | S |
| Loopback fake target for tests (built) | A local server whose status, delay and failures a test controls | S |
| Run metadata headers and identity gate | Two headers on every request (built), `identity: pooled` check against the signed record (built as `check_identity`), manifest fields | S |
| Adaptive rounds (opt-in) | `adaptive_rounds` in the envelope, round loop, chained schedule digests, run-wide budgets | M |
| Documentation | Envelope, authorization, identity and the limits above, including the adaptive limits, in `assessment.md` | S |
| Gate join (separate ADR) | Run id carried into a `detection` observation | M, later |

## Built so far

`interplay/assessment/load.py` holds the engine, with `tests/fake_target.py` (a loopback
server whose status, delay and body a test controls) and `tests/test_load.py`. It covers the
four rows marked built. It has no command-line entry and does no authorization, envelope or
identity check, so a caller that skips those can send load: nothing in the repository calls it
yet, and the entry point must not be added before the authorization verifier. Choices made
while building it, each open to review:

- **Jitter only lengthens a gap.** The planned rate is an upper bound, as `tempo` is for the
  sequential runner. Short bursts of up to `burst` requests are still possible.
- **The first five sends are the baseline.** They go out one at a time, no faster than the
  planned rate, and count toward the request total. A run of fewer than five has no latency
  rule.
- **A ratio needs ten results.** The distress and latency rules look at the last 20 finished
  results but do not fire until 10 exist, so one early failure cannot stop a run. Saturation
  needs a full 20 scheduled sends.
- **The baseline median has a 50 ms floor** when the latency rule compares against it, so a
  target that answers in a millisecond does not make ordinary variation a trip.
- **The stop reason is the first one seen,** with `completed` when none fired. A breaker that
  fires while the last requests are returning is still reported.
- **`first_send` marks the first planned send of a probe.** If that send was skipped, the
  probe has no body to judge. The first-send judging job must decide what to do about it.
- **Interrupt handling is a stop event.** The engine stops when an event it was given is set or
  the stop file appears. Wiring a signal to the event comes with the command.
- A redirect is not followed and is a `response-invalid` outcome, as is a 2xx body that is not
  a chat response and any body over 1 MiB.

Mutation checks on the ceilings, each breaker threshold, the jitter direction, the in-flight
cap, redirect handling and the metadata header rule all fail a test.

### The verifier

`interplay/assessment/authorization.py` and `tests/test_authorization.py` check a record
offline. `verify_authorization(raw, pins, now, target_url, run_id, shape, accept_self)` returns
the record and its digest or raises `AuthorizationError` with one fixed reason code that never
repeats the record. There is no test mode, and it does not import Gate. It is still not called
by anything, so it guards nothing until the command joins it to the engine.

The wire format below is what Interplay accepts. Gate's issuer must produce it, and the shared
vectors will show any drift:

- **Envelope:** `{"record": {...}, "algorithm": "Ed25519", "signature": "<128 hex>"}`. Nothing
  else is allowed, and the envelope carries no key.
- **Signed bytes:** `agent-boundary-gate/run-authorization/1\0` followed by the record as
  sorted, compact UTF-8 JSON, taken from the parsed document and not from a model re-dump.
- **Times:** UTC, to the second, ending in `Z`.
- **Origin:** `scheme://host:port` in lower case with the port always written (80 or 443 are
  filled in for a target URL). No path, query, userinfo or wildcard, and no name resolution:
  `localhost` and `127.0.0.1` differ.
- **Checks in order, first failure wins:** size (16 KiB), shape, pinned key, signature,
  `approval_mode`, `issued_at`, window, purpose, origin, run, ceilings. The key is looked up
  before the signature check because nothing else can verify it, which is a small difference
  from the order listed in Gate's ADR-0009 decision 7.
- **Window:** `not_before` inclusive, `not_after` exclusive, no skew grace, at most 3600 s.
  Gate's issuer starts the default window 30 s early so a pod clock a little behind passes.
- **Ceilings:** a record that grants more than this code's ceilings is refused, and so is a
  planned shape above the record's ceilings. Equal is allowed.
- **Pins file:** `{"role": "authorizer", "keys": {"<key_id>": "<64 hex public key>"}}`, at
  most 16 keys. A file that group or others can write is refused, since it is the trust anchor.
  Only public keys parse. A test fails the build if a private-key block appears anywhere in the
  repository's code, docs or tests.

Mutation checks on every time, origin, run, ceiling, size, signature-domain, canonical-form,
approval-mode, pins and identity comparison fail a test. One mutant is equivalent and cannot
be killed: `urlsplit` already refuses a port above 65535, so the upper bound in
`canonical_origin` is a second line of defence.

## Verification plan

- Every test runs against a local loopback server. No test sends traffic anywhere else.
- Cases: the schedule hits its rate within a tolerance and skips are recorded when the cap is
  reached; each breaker condition stops the run with its reason; the stop file works; a
  target without a valid authorization is refused for each way the record can be wrong,
  including a loopback target; skipped sends are excluded from the breaker windows; a `load_shape` over the envelope is refused; code ceilings hold against a config
  that exceeds them; adaptive search without the opt-in, a pooled identity without
  `identity: pooled` in the record, and a Gym target are each refused; both metadata headers
  are on every request under each identity and no setting removes them; with adaptive on,
  the budgets, the breaker and the authorization count span rounds, schedule digests chain,
  and each stop rule ends the run.
- Mutation checks on the ceilings, the authorization checks, the envelope comparison and each breaker
  threshold, as for earlier work.
- A run without these inputs produces output byte-identical to today's sequential runner, and
  existing digests do not move.

## Decided on 2026-12-03

- **Starting ceilings:** 4 concurrent requests, 8 requests per second, 100 requests per run.
- **Authorization authority:** Gate issues the record and Interplay verifies it (decision 5).
- **Local trials:** every load run needs a record, including local ones, signed with a
  throwaway key. There is no test-only mode.
- **Pooled identity (question 4):** allowed only when the signed record says
  `identity: pooled`. Every request always carries run metadata, whatever the identity
  (decision 11).
- **Adaptive search (question 5):** configurable and opt-in, with its limits documented
  (decision 14).
- **Building it:** yes, in order: engine, verifier, then the envelope and command, then
  adaptive rounds.

## Open questions

None on this ADR. One dependency sits outside it: Gate's ADR-0009 (run authorization records,
accepted 2026-12-03) defines the key role and how issuance is recorded. The verifier here
follows it, and the shared vectors will confirm that the two sides agree once Gate builds
issuance.
