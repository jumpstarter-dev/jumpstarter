# jumpstarter-overdrive

Scale and performance tests for Jumpstarter clusters
([JEP-0019](../../../docs/source/contributing/jeps/JEP-0019-scale-performance-testing.md)).

The runner creates clients and exporters in a test namespace, starts a mock
exporter (a real exporter with `MockPower` and `EchoNetwork` drivers) for each
exporter, and drives load through the real controller and router. It needs no
hardware and no controller changes.

## Usage

```yaml
# perf.yaml
cluster:
  context: kind-jumpstarter     # required: never defaults to the current context
  namespace: jumpstarter-perf   # must exist; overdrive never creates or deletes namespaces

scenarios:
  lease-scheduling:
    load:
      exporters: {min: 20, max: 100, step: 20}
      clients: {min: 10, max: 50, step: 10}
      concurrent_leases: {min: 10, max: 50, step: 10}
      hold: 1s
      warmup: 10s
      duration: 60s
      repetitions: 3
      operation_timeout: 30s
  client-churn:
    load:
      concurrent_clients: {min: 10, max: 100, step: 10}
      duration: 30s
  exporter-churn:
    load:
      concurrent_exporters: {min: 5, max: 25, step: 5}
      duration: 60s
  router-traffic:
    load:
      exporters: 60
      clients: 50
      concurrent_sessions: {min: 10, max: 50, step: 10}
      payload_bytes: 4096         # default
      warmup: 10s
      duration: 60s

mock_exporters:           # optional, these are the defaults
  runtime: hosted         # or: process
  per_host: 25            # exporters per host process (hosted only)

output: ./results
```

```shell
jumpstarter-overdrive list-scenarios
jumpstarter-overdrive run --config perf.yaml --include lease-scheduling
jumpstarter-overdrive cleanup --config perf.yaml --run-id <run-id>
```

With a relative `output` path, run `cleanup` from the same working directory
as `run` so it can find the local recovery ledger.
Use `cleanup` only after the runner has exited. Recovering local processes
requires Linux pidfds and a readable procfs in the original PID namespace,
under the same user. Legacy or unverifiable records leave the recovery files
in place and return an error; the Kubernetes label sweep still runs.

Ranges advance together, so every range in a scenario must produce the same
number of steps. Each step and repetition gets fresh clients and exporters.
Setup and cleanup happen outside the measurement window.

`idle-fleet` and `lease-pileup` are opt-in scenarios for targeted experiments;
see [Example configurations](#example-configurations).

## Mock exporters

`runtime: hosted` (the default) runs up to `per_host` exporters in one host
process (`python -m jumpstarter_overdrive.host`), each through the same
exporter code as `jmp run`, stopping with unregistration as `jmp run` does on
SIGTERM. Hosts start as needed. A full host takes about 130 MiB, about 5 MiB
per exporter, so one machine can run hundreds. This differs from JEP-0019,
which shows one `jmp run` per exporter; it is deliberate, since it cuts memory
per exporter from about 240 MiB to about 5 MiB.

`runtime: process` runs one `jmp run` per exporter, with its supervisor and
forked child (about 240 MiB each, so about 60 per machine). Use it to check
that hosted results match real exporters.

Hosted exporters differ from `jmp run` in ways that matter at the edges:

- They share one event loop and CPU core per host, so a busy host can add
  latency. Watch host CPU, or lower `per_host`.
- Each exporter session adds a handler to the process-wide root logger. Hosts
  set the root logger to WARNING, but it does not re-filter propagated records:
  driver INFO logs can still reach other sessions' handlers. Telemetry applies
  its own log threshold.
- No supervisor: an exporter that exits (for example after failing to
  register) is not restarted, and there is no per-exporter metrics server.

The repetition summary records the runtime in `mock_exporter_runtime`.

## Example configurations

`examples/` holds explicit workload profiles; there is no profile machinery.
`reference.yaml` freezes the general comparison points: `lease-scheduling` with
400 exporters, 400 clients and 200 concurrent leases; `client-churn` with 500
concurrent clients; `exporter-churn` with 250 concurrent exporters; and
`router-traffic` with 50 sessions at 4 KiB. `reference-router-64k.yaml` is the
separate 64 KiB router point. Keep these unchanged between versions being
compared.

`idle-fleet.yaml` and `lease-pileup.yaml` are fixed references for the two
opt-in scenarios. `idle-fleet-baseline.yaml` is the zero-exporter control (a
fixed 0, since ranges are positive). `capacity-crc.yaml`, `capacity-rosa.yaml`,
`capacity-idle-fleet.yaml` and `capacity-lease-pileup.yaml` are opt-in,
cluster-specific sweeps; bound them to the cluster under test rather than
treating them as universal limits.

### Idle fleet

`idle-fleet` creates `exporters` mock exporters and no clients or leases, then
holds them through warmup and the measurement window. It records no per-cycle
metrics. Idle health comes from the existing observation and metrics:
`exporters_lost_during_measurement` in the summary, plus the optional resource
and controller-runtime tables over the same window. `exporters: 0` is valid for
a controller baseline.

### Lease pile-up

`lease-pileup` prefills `retained` ended leases during setup, then runs ordinary
`lease-scheduling` cycles on top. Prefill uses normal create/ready/release cycles
and skips only the final Lease delete; it is outside the measurement window and
counts toward the quota check (`concurrent_leases + retained`). Prefill has a
real lower bound: each retained lease needs a full cycle including the whole
`hold`, spread over `concurrent_leases` workers, so `retained / concurrent_leases
x hold` is pure hold time before the first measurement (2,000 retained at a 1 s
hold over 10 workers is at least 200 s of holds, plus the create, watch-confirmed
ready and release of every cycle). Only leases whose end was confirmed are
retained, and the expected set is verified by UID, pool labels and client
binding before measurement and again after it, so the retained load stays fixed.
A retained snapshot must also show `status.ended`, the controller's
`jumpstarter.dev/lease-ended=true` label (persisted after the status, so
verification waits for it) and no `deletionTimestamp`; the ended label is never
part of the run selector, because extras and the fixed-0 control must stay
visible to the exact-set check. These are boundary checks, not continuous
monitoring; the fixed-0 control also verifies that no measured lease is left
behind. A failed prefill falls through to the normal UID-preconditioned cleanup,
and the repetition's cleanup sweep removes the retained leases afterward — one
serial delete per lease, each waiting for the object to be gone, so removing
thousands of retained leases can itself take a long time. `retained` may
be a fixed value or a range; a fixed 0 is the no-pile-up control.

## Measurements

State changes are observed with one Kubernetes watch per resource type,
restricted to the run's label, and timed when the runner receives the event.
They are client-observed durations, including network and API server overhead.

`lease-scheduling` records per lease cycle:

| Field | From | To |
| --- | --- | --- |
| `assignment_ms` | before `CreateLease` | lease shows an exporter |
| `lease_ready_ms` | before `CreateLease` | lease `Ready` condition |
| `exporter_lease_ready_ms` | before `CreateLease` | exporter reports `LeaseReady` |
| `release_lease_ended_ms` | before `DeleteLease` | lease ended |
| `release_exporter_available_ms` | before `DeleteLease` | exporter reports `Available` |
| `delete_ms` | Lease object delete call | call returns |

`client-churn` creates no exporters or leases. Each worker repeatedly creates a
Client object, waits for its credential, and deletes it. Per cycle it records:

| Field | From | To |
| --- | --- | --- |
| `create_ms` | Client object create call | client shows `status.credential` |
| `delete_ms` | Client object delete call | client `DELETED` event |

The controller writes `status.credential` only after creating the credential
Secret, so `create_ms` ends when a client config can be built; reading the
Secret is not timed. Clients have no finalizer, so `delete_ms` ends when the
runner receives the client's `DELETED` event: runner-observed deletion
latency that includes watch delivery and network overhead, not API-server
time alone. The Secret is garbage-collected afterward and not timed.

Every deletion is confirmed by one extra read after the `DELETED` event —
a label-selector-filtered watch also emits a genuine `DELETED` when a label
flip drops a live object from the selector — and the repetition ends if the
client's UID is still there. The read sits outside `delete_ms`, so it is not
part of the stage measurement, but it is part of each cycle's wall time and
therefore of cycle throughput.

`exporter-churn` runs `concurrent_exporters` closed-loop workers. Each cycle
creates an Exporter, starts its mock runtime, waits until it is available,
stops the runtime and deletes the Exporter, without leases:

| Field | From | To |
| --- | --- | --- |
| `create_ms` | before the Exporter create call | exporter shows a credential |
| `runtime_start_ms` | runtime start call | call returns |
| `available_ms` | runtime start call | exporter reports `Available` and is `Online` |
| `disconnect_ms` | runtime stop call | exporter is `Offline` and its devices have been cleared |
| `delete_ms` | Exporter object delete call | deletion observed |

A stop that the host never acknowledges within its bounds fails the
repetition instead of starting another cycle, so a runtime the run no longer
tracks cannot contaminate later measurements. The same applies to an Exporter
that bounded cleanup cannot confirm deleted: the cycle records a
`cleanup_error` and the repetition ends rather than start another cycle
against leftover quota, unless a fresh read confirms the object is gone. A
create whose failure-path cleanup finds an object without this pool's labels
is never deleted; only owned objects are, under a UID precondition when the
create call itself failed. A read that cannot establish which it is — a
malformed response, an unusable object — fails closed like an unconfirmed
deletion.

Every deletion is confirmed by one extra read after the `DELETED` event —
a label-selector-filtered watch also emits a genuine `DELETED` when a label
flip drops a live object from the selector — and the repetition ends if the
exporter's UID is still there. The read sits outside `delete_ms`, so it is not
part of the stage measurement, but it is part of each cycle's wall time and
therefore of cycle throughput.

`available_ms` starts before the runtime start call, so it covers the whole
path to a usable exporter whatever the runtime does inside that call. In both
runtimes the call reads the exporter's credential first. The hosted runtime then
returns once its host has created the exporter, before it registers. The process
runtime returns after spawning `jmp run`; Python interpreter startup and imports
happen afterwards on the load generator and are part of `available_ms`, not
`runtime_start_ms`. Watch the runner's `children_cpu_seconds`: once the load
generator runs out of CPU, cycles/s stops growing for reasons unrelated to the
cluster.

`disconnect_ms` ends at the exporter's last shutdown write: it reports
`Offline`, then unregisters, which clears the device list. The time
the runtime then takes to exit counts only toward the cycle duration.

`router-traffic` holds one session per worker for the whole repetition and
measures traffic through the router, apart from lease scheduling. Before the
measurement window, each worker acquires a lease (timed with the watch, as
above) and connects the way `jmp shell` does: `Dial` returns a router endpoint
and token, a local socket is tunneled through a router stream to the exporter,
and the client opens the exporter's echo driver. These setup samples
(`"setup": true` in `operations.jsonl`, `setup` in `summary.json`) record:

| Field | From | To |
| --- | --- | --- |
| `lease_ready_ms` | before `CreateLease` | lease `Ready` condition |
| `dial_attempts` | | `Dial` calls made |
| `dial_ms` | before the first `Dial` | `Dial` returns router endpoint and token |
| `connect_ms` | before the first `Dial` | exporter answers through the router (`GetReport`) |
| `session_ready_ms` | lease `Ready` observed | first echo verified |

`Dial` is retried like the jumpstarter client does while the exporter is not
ready yet: lease `Ready` can precede the exporter's readiness, which the
controller also waits for server-side with a backoff starting at 500 ms. If any
session fails to open, the repetition fails.

Each measured cycle is one echo of `payload_bytes` random bytes, sent as one
driver-stream message on the
worker's session, checked byte for byte:

| Field | From | To |
| --- | --- | --- |
| `rtt_ms` | before sending the payload | whole payload received back |
| `bytes` | | bytes sent plus received (2 x `payload_bytes`) |
| `reconnect_ms` | before reconnecting | session connected again |

Each expanded step caps `payload_bytes` at 3 MiB (3,145,728 bytes), leaving
protobuf headroom below the standard 4 MiB gRPC message limit. There is no
application-level framing.

The summary adds the repetition's total `bytes` and `bytes_per_second` over the
measurement window. A failed echo (broken stream, timeout, mismatch) is an
error; the worker's next cycle reconnects on the same lease and records
`reconnect_ms`. Sessions close and leases are released after the window, also
on failure or interrupt.

Echoes are too many to record one by one (thousands per second), so
`operations.jsonl` holds one `echo_bucket` record per worker and second for the
successful echoes:

```json
{"op": "echo_bucket", "worker": 3, "start_utc": "2026-12-09T21:21:04.512+00:00", "warmup": false,
 "outcome": "ok", "second": 12, "count": 287, "rtt_ms_min": 2.1, "rtt_ms_max": 9.8, "rtt_ms_sum": 951.3,
 "rtt_ms_histogram": {"38": 1, "58": 40, "60": 120, "62": 90, "64": 30, "80": 5, "115": 1}, "bytes": 2351104}
```

`second` counts whole seconds of monotonic time since the measurement window
opened (negative during warmup, whose buckets are flagged `warmup` and left out
of the summary), and `start_utc` is when the bucket's first echo began. `count`
and `bytes` cover the bucket's successful echoes. `rtt_ms_histogram` maps a
bucket index to the number of echoes in it: bucket `i` holds the round trips in
(g^(i-1), g^i], with g = 1.0202, so reporting a bucket as `2 g^i / (g + 1)` is
off by at most 1% for any echo. Summary percentiles (nearest-rank, merged
across all buckets) are therefore within 1% of the exact ones, besides the
0.1 ms rounding of the samples; `completed_cycles`, `bytes` and the min and max
are exact. Failed echoes are not bucketed: each is its own record with its
`stage`, `error` and `outcome` (`error` or `timeout`), and so is each cycle that
reconnected first (it has `reconnect_ms`, `rtt_ms` and `bytes`). Both are rare.
A bucket is written when its second is over, or when the window ends, so
`operations.jsonl` stays small (about 1 line per worker and second) and the
runner keeps only these records in memory.

This measures steady-state traffic over open sessions, not what a single
`jmp shell` command costs. A typical command acquires a lease, dials, runs and
releases every time, so most of its wall time is lease scheduling and `Dial`;
here those happen once per worker and appear only in the setup samples
(`lease_ready_ms`, `session_ready_ms`). For the per-command cost, combine
`lease-scheduling` with `session_ready_ms`.

If a watch has to re-list (its resource version expired), states seen only in
the re-list are counted as `unobserved` rather than given a wrong time, and
objects missing from it count as deleted. A watch that fails with a connection
error, a timeout, a 429 or a 5xx resumes after a backoff of 1, 2, 4, 8 and 16
seconds; a sixth consecutive failure ends the run. Resuming replays missed
events, but times them on receipt, so samples spanning an outage are inflated.
Each repetition's `summary.json` therefore reports, next to `watch_gaps` (the
re-lists), `watch_interruptions` (the retries) and `watch_downtime_seconds`
(the time from each interruption until the watch was requested again, a lower
bound). The calls that create, list and delete objects have a 30 second
deadline, and fetching credentials during setup has the operation timeout.

Each repetition also reports `achieved_concurrency`, the mean number of cycles
in flight during the measurement window: the total duration of measured cycles
divided by the measured time. The runner times each cycle itself, so bucketed
echoes count as before. It is approximate, since a cycle started near
the end of the window counts in full, and falls below the configured
concurrency when cycles fail and workers pause, or when workers are slow to
start their next cycle.

## Controller and router metrics

Both are optional and summarized over each repetition's measurement window,
so warmup, setup and cleanup are excluded. When collection fails or is not
configured, summaries say `unavailable` with a reason; missing data is never
reported as zero.

```yaml
components:                       # optional; these are the defaults
  controller: {selector: component=controller}   # namespace defaults to cluster.namespace
  router: {selector: component=router}

monitoring:                       # resource metrics from Prometheus
  url: https://thanos-querier.openshift-monitoring.svc:9091
  token_env: OVERDRIVE_PROMETHEUS_TOKEN   # environment variable with a bearer token
  verify_tls: true
  interval: 1m                    # the source's sample spacing

controller_metrics:               # the controller's controller-runtime metrics
  port: 8080
  interval: 5s
```

The `monitoring.url` must be reachable from wherever the runner runs: the default
`thanos-querier.openshift-monitoring.svc` resolves only inside the cluster. To run from a
workstation, forward the service first, for example
`kubectl port-forward -n openshift-monitoring svc/thanos-querier 9091:9091`, point
`monitoring.url` at `https://localhost:9091`, and either set `verify_tls: false` for the
forwarded endpoint or trust the cluster CA on the workstation. A runner executing inside the
cluster (see the JEP-0019 in-cluster investigation) can use the `.svc` URL directly. When
`token_env` is set, `monitoring.url` must be `https`: the runner refuses to send the bearer
token in cleartext, and authenticated queries never follow redirects. Anonymous `http`
endpoints stay valid.

**Resource metrics** come from the kubelet's cAdvisor metrics in Prometheus:
CPU (`container_cpu_usage_seconds_total`, cores), memory working set
(`container_memory_working_set_bytes`), and network receive/transmit
(`container_network_*_bytes_total`, pod-level, so counted once per pod). After
each window the runner waits up to the remainder of one resource monitoring
`interval` for the sample that closes it, then queries the raw samples around
the window. This wait comes before the scenario's cleanup, so the closing
sample covers idle time rather than cleanup load. Repetitions that fail or are
interrupted skip the wait and clean up at once; samples taken after cleanup
starts are excluded from that repetition's summary, so an uncovered window tail
shows up as missing `coverage` instead of cleanup load. The exclusion covers only
the current repetition's cleanup: a sample taken during the previous repetition's
teardown can still serve as the next window's baseline and appear in its samples
file. Rates are
computed between consecutive samples: a counter that goes down was reset by a
restart and counts from zero, and samples further apart than twice `interval`
leave a gap. Each metric reports its mean and peak, byte totals for network,
`coverage` (the share of the window with samples) and
`max_sample_spacing_seconds`: a value is averaged over sample intervals that
overlap the window, so with sparse samples it also reflects the seconds around
it. Values are reported per replica and
summed per component. A window shorter than five `interval`s holds only a few
samples, so its figures are coarse: the repetition's `resource_metrics.warnings`
and `report.md` say so.

**Controller metrics** are scraped from each controller pod's `/metrics`
through the Kubernetes API pod proxy, every `interval`, for the whole run:
reconcile rates and counts by controller and result, reconcile errors, work
queue depth (mean/max) and add rate, active workers, and
`controller_runtime_max_concurrent_reconciles`. Reconcile-time and queue-time
histograms are kept in the samples but not reported: on the Jumpstarter
controller their counts disagree with `controller_runtime_reconcile_total`.
Before cleanup, the runner also waits for a controller scrape started at or
after the window's end, bounded by the discovery/scrape period plus the API
request timeout. The controller and resource waits overlap when both are enabled.

These controller-runtime metrics go beyond JEP-0019, which asks only for
controller and router CPU, memory and network. They are included because the
resource metrics alone could not explain the throughput plateaus: the
controller's queue depth and worker counts did.

The raw samples of both kinds go to the repetition's `metrics.jsonl` (see
[Results](#results)). A failure to collect either kind is reported as `unavailable` with its reason,
per component for resource metrics so that one component's data survives the
other's failure, and never fails the run.

## Results

```text
results/<run-id>/
  config.yaml   summary.json   report.md   owned.jsonl
  <scenario>/s01-r1.summary.json
  <scenario>/s01-r1.operations.jsonl
  <scenario>/s01-r1.metrics.jsonl
```

Files are named by step and repetition (`s01-r1` is step 1, repetition 1); the
step number is padded so that files sort, to three digits for runs of more
than 99 steps. Each repetition's summary includes its resolved `load`.

`metrics.jsonl` is written only when monitoring or `controller_metrics` is
configured and collected samples. It holds the repetition's raw samples from
all pods, ordered by time. Each line has `kind` (`resource` or `controller`),
`component`, `namespace`, `pod` and `uid`, so replacement pods are
distinguishable while their series carry the pod's UID. A resource series
without a UID label is ambiguous when pods reuse a name: its lines record
`uid: null` and the `candidate_uids` that shared the name, so the sample
cannot be attributed to one pod (such names are listed in `ambiguous_pods`).
Resource lines also have `metric`, `container` (or
`interface` for network), and `value`, controller lines the scraped `series`.
If the file can't be written, the summaries keep their figures and say so in
`samples_error`.

`report.md` has the run status, the repetitions by status and any quota
warnings, then per scenario a table of steps and repetitions (with bytes per
second for scenarios that sum bytes). Each repetition lists its achieved
concurrency, watch gaps and interruptions, exporters lost during measurement (a
capacity shortfall), setup latencies and any summary error, followed by resource
and controller-metric tables, linking to each summary, operations and metrics
file.

Exporter configs (they hold tokens) and logs (one per host, or one per
exporter in process mode) are in a private temporary directory printed at the
end of the run, never in the results. The monitoring token stays in its
environment variable.

The run's `summary.json` records what was measured: the Kubernetes version,
the node count with total allocatable CPU and memory, and the controller and
router deployments, found through `components` (replicas, images and the
digests their pods run, resource requests and limits). These identify the
Jumpstarter version and bound the results; compare runs only against the same
cluster size and limits. Sections the credentials can't read say so instead of
failing the run. Its `repetitions` list points to every repetition's summary
with its status, including failed and interrupted ones.

Before generating load, the runner compares the namespace's ResourceQuotas
with the most objects the run has at once (`count/clients.jumpstarter.dev`,
`count/exporters.jumpstarter.dev`, `count/leases.jumpstarter.dev`, and
`count/secrets` for the credential of each client and exporter). It warns, and
records under `quota` in the run summary, when a quota leaves less room than
that; it still runs. Churn can push peak Secret usage above that plan: a cycle
creates a fresh credential Secret before Kubernetes garbage-collects the
previous cycle's owned one, so a throttled run shows it in the preflight
headroom facts rather than in the object count.

## Permissions

The kube context needs, in the test namespace: create/get/list/watch/delete on
`clients` and `exporters`, get/list/watch/delete on `leases`, list on
`exporteraccesspolicies`, and get on `secrets` and `configmaps`. With
`monitoring` or `controller_metrics`, it also needs list on `pods` in the
component namespaces; with `controller_metrics`, get on `pods/proxy` in the
controller namespace. The runner checks this before generating load. The
monitoring token needs read access to the cluster's metrics, for example the
`cluster-monitoring-view` role on OpenShift. Recording cluster facts
additionally uses list on `nodes` (cluster-wide) and on `deployments` and
`pods` in each configured component namespace (the test namespace when unset).
The quota check uses list on `resourcequotas` in the test namespace, where allowed.

## Namespace

The controller manages a single namespace, so the test namespace is the
controller's own. **Run Overdrive in a namespace dedicated to the run.** Run
labels keep the run's own requests and cleanup apart from other users — leases
only select the run's exporters, and cleanup only deletes the run's objects —
but they do not make the run's mock exporters unleaseable: on a shared
controller another client can acquire them, its leases can keep run exporters
from being reclaimed as unresolved dependencies, and deleting an exporter a
lease references cascades to the lease. The controller's load is shared in any
case, so other activity in the namespace affects results and vice versa.

The runner refuses namespaces that contain exporter access policies: with any
policy present, the controller denies clients that no policy matches, which
includes the test clients.
