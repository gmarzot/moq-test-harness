# Recording and sharing test runs

Use the repository for reusable tooling, examples and measurement rules. Keep a
team test journal in an access-controlled documentation space, and store each
run's raw evidence in an access-controlled artifact location. A wiki entry should
link to evidence; it should not become the only copy of a run.

Actual measurements, deployment identities and private operational procedures do
not belong in this repository or its pull requests. An internal mirror follows
the same rule so changes can move safely between mirrors. See
[CONTRIBUTING.md](CONTRIBUTING.md) and [MANAGED-HOSTS.md](MANAGED-HOSTS.md).

## A small workflow

1. **Before running:** write the question, one intended change, acceptance criteria,
   duration and stop conditions. Pin the relay and client builds. Check for an
   existing run and verify health, time synchronization and the network path.
2. **Run:** use a unique run ID, save the effective configuration and commands,
   collect relay and client telemetry, and retain failures as well as successes.
3. **Assess:** evaluate delivery, population and latency together. Mark missing
   or incomplete evidence explicitly. Separate observations from explanations.
4. **Record:** add one row to the journal index and a short detailed entry using
   the template below. Link an immutable artifact archive and code revisions.
5. **Close:** verify load jobs stopped and record the relay's final health. Choose
   the next experiment only after reviewing the evidence.

For quick comparisons, use the same short hold, population, rate, payload shape,
client placement and acceptance rules. Change one variable where possible. A
short passing run is a screening result, not a sustained capacity guarantee.

## Journal index

Keep this index in the team documentation space, outside the shared repository:

| Run ID / time zone | Question / change | Builds | Load shape | Verdict | Evidence | Next action |
|---|---|---|---|---|---|---|
| `<run-id>` | `<single comparison>` | `<immutable refs>` | `<rate, population, duration>` | `<pass/fail/inconclusive>` | `<archive link>` | `<owner and follow-up>` |

Use explicit states: **planned**, **running**, **complete**, **failed**, or
**inconclusive**. An applied deployment change and a completed traffic test are
separate facts. Avoid reporting an untested configuration as a result.

## Run entry template

Copy this template into the private journal for each run or closely related suite:

```text
Run ID and date/time zone:
Owner:
Question and hypothesis:
State and verdict:

Baseline and intended change:
Harness commit / branch / review link:
Relay version, image digest or executable hash:
Load-generator versions and image digest:
Configuration archive and exact command:

Topology and path:
  Relay and client host sizes, architecture, NIC and bandwidth allowance:
  Client count and publisher placement:
  Public/private path, transport, protocol draft, congestion control:
  TLS validation and clock synchronization checks:
  CPU affinity/workers, container limits and host tunings:
  Measured path ceiling and measurement timestamp:

Workload:
  Tracks, payload rate, object size/rate and group duration:
  Subscribers per client and total; join pattern:
  Warmup, steady interval and total duration:
  Acceptance criteria and stop conditions:

Observed result:
  Actual population and delivered payload rate:
  Latency percentiles, aggregation method and loss:
  Host/NIC throughput, relay CPU/memory, client CPU and socket drops:
  Tool exits, missing samples and failure intervals:

Interpretation:
  What the data demonstrates:
  What remains uncertain / confounders:
  Comparison with prior run IDs:

Evidence link and retention owner:
Cleanup and final service health:
Next experiment:
```

Distinguish payload throughput from NIC throughput and provisioned bandwidth.
Report the worst client/shard percentile as such; do not label it a pooled
percentile. Adaptive high-water counts are not automatically sustained capacity.
A fixed-population run does not back off when latency crosses its threshold.

## Evidence retention

Keep each run's manifest, effective scenarios, commands, build identities, raw
client reports, process exit records, relay logs and separate host telemetry.
Keep failed intervals and preflight errors. A concise summary should be
reproducible from that archive.

The ignored `results/` and `.testbed/` directories are useful working locations,
but a laptop-only path is not a shared artifact link or a backup. Copy completed
archives to an approved team location and record its retention policy. Exclude
credentials, tokens, private keys and secret contents from archives and journals;
review logs before sharing. Deployment identifiers and host details require an
appropriately restricted destination.

See [MANAGED-HOSTS.md](MANAGED-HOSTS.md#short-video-suite-for-an-existing-relay)
for the short video suite and its multi-client acceptance report, and
[BENCHMARKING-GUIDE.md](BENCHMARKING-GUIDE.md) for measurement design.
