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
  context: kind-jumpstarter     # required on a workstation: never defaults to the current context;
                                # omit inside a cluster pod to use its service account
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
`pods` in each configured component namespace (the test namespace when unset);
the in-cluster example does not grant `deployments` list, so the deployment
facts report `unavailable` there. The quota check uses list on
`resourcequotas` in the test namespace, where allowed; the in-cluster example
grants it.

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

## Running inside the cluster

The runner also runs as a Kubernetes Job, using the pod's own service account
instead of a kubeconfig. Omit both `context` and `kubeconfig` in the run
config; that combination is only valid inside a pod (outside, the runner asks
for a context rather than defaulting to the current one). The in-cluster
credential path is overdrive-local — a thin subclass of the shared
`jumpstarter_kubernetes` API classes — so no shared package is modified.
Everything else, including `cleanup`, works the same.

```yaml
cluster:
  namespace: jumpstarter-lab   # the controller's namespace; no context here
output: /results               # mount a PVC here; the pod's filesystem dies with it
```

### Smoke first

The ConfigMap in `in-cluster.yaml` carries the main run: 100 exporters,
50 clients and 50 concurrent leases, sized with `cpu: 2` / `memory: 2Gi`
(requests equal limits). Before using it, prove the whole path with a tiny run —
replace only the `scenarios:` block in the ConfigMap's `perf.yaml` (keep
`cluster:` and `output:`), then apply the example for your platform as shown
below. Watch `kubectl logs -n jumpstarter-lab -f job/overdrive-run`, and confirm
`<output>/<run-id>/summary.json` lands on the PVC:

```yaml
scenarios:
  lease-scheduling:
    load:
      exporters: 2
      clients: 1
      concurrent_leases: 1
      warmup: 2s
      duration: 10s
      repetitions: 1
```

Then scale back to the shipped values. The tiny run exercises the same code
paths (service account auth, namespace RBAC, quota preflight, PVC output);
it just does it with three objects.

### Example manifests

Example manifests are in
[examples/in-cluster](examples/in-cluster/): a ServiceAccount, a Role and
RoleBinding scoped to the namespace, a ConfigMap holding the run config, a PVC
for the results, and the Job itself. Optional grants are in
[monitoring-rbac.yaml](examples/in-cluster/monitoring-rbac.yaml): a namespaced
`overdrive-controller-metrics` Role/RoleBinding (`pods/proxy get`, for the
controller-runtime metrics), a cluster-scoped `overdrive-nodes` ClusterRole
(`nodes list`, for cluster facts) and an `overdrive-monitoring` ClusterRoleBinding
(`cluster-monitoring-view` on OpenShift, for Prometheus). The stock example
does not need these grants. If you enable `controller_metrics`, apply the
namespaced grant first or preflight will reject the run. Apply only the grants
you need, in the same namespace the run uses. To apply the full file, use
`kubectl apply -n jumpstarter-lab -f examples/in-cluster/monitoring-rbac.yaml`; the
namespaced grant lands there, the cluster-scoped objects are unaffected by
`-n`. The `cluster-monitoring-view` ClusterRole is an OpenShift built-in; other
clusters need an equivalent ClusterRole of their own, and the binding's
`roleRef` pointed at it — a binding naming a ClusterRole that does not exist
grants nothing. [kustomization.yaml](examples/in-cluster/kustomization.yaml)
and [vanilla-kubernetes-patch.yaml](examples/in-cluster/vanilla-kubernetes-patch.yaml)
are a documented overlay for generic Kubernetes; see the next section. The
example does not grant `deployments` list, so the deployment facts (replicas,
images, digests) report `unavailable`; grant it yourself if you want them.

### Choosing a different namespace

The example ships with `jumpstarter-lab` in three places that must agree: the
`namespace:` in the embedded `perf.yaml`, the `-n` flag on the apply and
`kubectl` commands above and below, and the `namespace:` of the two
ClusterRoleBinding subjects in
[monitoring-rbac.yaml](examples/in-cluster/monitoring-rbac.yaml). Change all
three together: `kubectl -n` only changes where namespaced objects are created,
it cannot rewrite the subjects a binding names, and a binding naming a
ServiceAccount in another namespace grants nothing. The objects in
`in-cluster.yaml` carry no namespace of their own and land wherever `-n`
points, so only the embedded `perf.yaml` and the two binding subjects need
editing. The smoke run above also keeps whatever `namespace:` you settle on —
it replaces only `scenarios:`.

### Who runs as what: OpenShift vs generic Kubernetes

The Job keeps `runAsNonRoot: true` and no numeric `runAsUser`. Which identity
it actually gets, and who can read the results, differs by platform:

- **OpenShift**: run `kubectl apply -n jumpstarter-lab -f examples/in-cluster/in-cluster.yaml`.
  The SCC injects an arbitrary,
  non-root uid and an `fsGroup` from the namespace range, so the PVC files
  are group-accessible to every pod in the namespace (including the reader
  below). No changes needed.
- **Generic Kubernetes**: the base image has no numeric `USER` — the
  `python/Containerfile` final stage runs as root by default — so the kubelet
  rejects the base example's `runAsNonRoot` policy. Apply the documented
  overlay instead: `kubectl apply -n jumpstarter-lab -k examples/in-cluster`. It adds
  `runAsUser`/`runAsGroup`/`fsGroup` `65534` (the `nobody` user, which has a
  passwd entry in the Fedora base, so uid-resolution keeps working) and
  `fsGroupChangePolicy: OnRootMismatch` (no recursive chown of the 1 GiB
  volume on every mount). Not baked into `python/Containerfile` on purpose:
  that image is the OpenShift base too, and hard-coding one uid would change
  it for every consumer; the overlay gives generic clusters the numeric uid
  without touching the shared base.

The PVC has no ownership of its own — `fsGroup` is a pod-level setting. With
the overlay (or OpenShift's injection), the volume comes up group-`65534`
(or namespace-range) writable and the runner can create `/results/<run-id>/`.
Without it on generic Kubernetes the pod starts as non-root on a
root-owned volume and the run fails on its first write; do not paper over
that by relaxing `runAsNonRoot` or the read-only mounts — fix the overlay.

The reader pod below gets the same treatment: on generic Kubernetes run it
with the same numeric uid/gid/fsGroup as the overlay; on OpenShift drop the
numeric fields and let the SCC assign an arbitrary uid (the results are
group-readable within the namespace).

If the image registry needs authentication, add an `imagePullSecret` to the
ServiceAccount (a standard docker config JSON Secret) — the Job references the
ServiceAccount, nothing else.

The embedded `perf.yaml` is validated offline in `config_test.py`, and the
smoke and main values exercise the same scenario.

### The image

There is no published image with `jumpstarter-overdrive` in it; the published
`ghcr.io/jumpstarter-dev/jumpstarter` images are built from releases that do
not contain it. The actual image is one you build from this repository. The
standard [python/Containerfile](../../Containerfile) builds every workspace
wheel (including `jumpstarter-overdrive`), installs them into a
`uv`-managed virtualenv at `/jumpstarter` with
`PATH=/jumpstarter/bin:$PATH`, on a Fedora 44 base. The entry point is
`/jumpstarter/bin/jumpstarter-overdrive`:

```console
$ podman build -f python/Containerfile -t registry.example/jumpstarter:$(git rev-parse --short HEAD) .
$ podman push registry.example/jumpstarter:$(git rev-parse --short HEAD)
$ podman run --rm registry.example/jumpstarter:$(git rev-parse --short HEAD) /jumpstarter/bin/jumpstarter-overdrive --help
```

Build from a regular clone, not a worktree: hatch-vcs reads the repository's
git state during the build, and a worktree's `.git` file breaks it inside the
container. Do not swap in a random upstream tag for `REPLACE-ME` in
`in-cluster.yaml` — the placeholder fails fast on purpose, and a mistagged
image either lacks the binary or lacks the in-cluster config support.

The Job runs the CLI as PID 1, so
SIGTERM reaches the runner's interrupt handling (stop, keep partial results,
clean up, exit 130); set `terminationGracePeriodSeconds` generously (300s is a
safe start) since cleanup at scale takes minutes.

### Getting the results out (PVC reader)

Results live on the PVC; the completed Job pod is not a reliable `kubectl cp`
source. Read them with a short-lived, read-only reader pod after capturing
the logs. `READ-WRITE-ONCE` volumes detach when the Job pod is gone, so:

1. `kubectl logs -n jumpstarter-lab job/overdrive-run` — capture the run id and anything you need.
2. `kubectl delete -n jumpstarter-lab job overdrive-run` — the pod's filesystem dies with it; the
   results are safe on the PVC. Do **not** delete the PVC yet.
3. Create the reader in the same namespace (`kubectl apply -n jumpstarter-lab -f <reader.yaml>`).
   Any shell image works; using the same image keeps one
   provenance and one set of security settings. The reader only mounts the results PVC, so its
   pod spec sets `automountServiceAccountToken: false`. Generic Kubernetes, same
   numeric identity as the overlay; on OpenShift drop `runAsUser`,
   `runAsGroup` and `fsGroup` and let the SCC assign an arbitrary uid:

   ```yaml
   apiVersion: v1
   kind: Pod
   metadata:
     name: overdrive-results-reader
   spec:
     restartPolicy: Never
     # Only mounts the results PVC; it has no use for the service account token.
     automountServiceAccountToken: false
     securityContext:
       runAsNonRoot: true
       runAsUser: 65534
       runAsGroup: 65534
       fsGroup: 65534
       seccompProfile: {type: RuntimeDefault}
     containers:
       - name: reader
         image: registry.example/jumpstarter:<tag>   # your image from above
         command: ["sh", "-c", "sleep 3600"]
         securityContext:
           allowPrivilegeEscalation: false
           capabilities: {drop: ["ALL"]}
         volumeMounts:
           - {name: results, mountPath: /results, readOnly: true}
     volumes:
       - name: results
         persistentVolumeClaim: {claimName: overdrive-results, readOnly: true}
   ```

4. `kubectl cp -n jumpstarter-lab overdrive-results-reader:/results/<run-id> ./<run-id>`
   (fedora base images ship `tar`), then
   `kubectl delete -n jumpstarter-lab pod overdrive-results-reader`.
5. Keep the PVC until you have the artifacts you need; then delete it
   (`kubectl delete -n jumpstarter-lab pvc overdrive-results`). Nothing else
   accumulates cluster objects — cleanup already swept the run's.

### Points that differ from a workstation run

- **Partial runs** are cleaned with `jumpstarter-overdrive cleanup --config
  /config/perf.yaml --run-id <id>` from a follow-up pod with the same
  ServiceAccount and PVC mounted at the same paths. Cluster objects are swept;
  expect one cosmetic failure about the private workdir, which only the
  original pod could verify.
- **Prometheus metrics**: use the in-cluster service URL (e.g.
  `https://thanos-querier.openshift-monitoring.svc:9091`). The token is read
  from an environment variable while the pod's token is a file, so wrap the
  command in an exec'ing shell to keep Python as PID 1:

  ```yaml
  command: ["/bin/sh", "-c"]
  args:
    - export OVERDRIVE_PROMETHEUS_TOKEN=$(cat /var/run/secrets/kubernetes.io/serviceaccount/token) &&
      exec /jumpstarter/bin/jumpstarter-overdrive run --config /config/perf.yaml
  ```

  The monitoring stack's serving CA is usually not in the pod's trust bundle.
  Use a trusted HTTPS endpoint instead of disabling verification: set
  `monitoring.url` to an endpoint whose certificate the pod trusts, or add the
  serving CA to the image's trust store. If neither is available, leave
  `monitoring` disabled — the summaries report the metrics as `unavailable`.
- **Endpoints**: clients and exporters dial the endpoint the controller
  advertises, normally the external route or ingress hostname. Pods on OpenShift
  resolve and reach routes through the cluster router, so this works unchanged;
  on other clusters check that pods can resolve the ingress hostname. On CRC,
  the routes advertise `*.127.0.0.1.nip.io` names, which inside a pod point at
  the pod itself: add pod `hostAliases` pointing those names at the
  `router-default` service in `openshift-ingress` (see the comment in
  `in-cluster.yaml`); TLS is unaffected, since the router still serves the
  certificate for the hostname.
- **Placement**: run in a multi-node cluster to gain anything; on a single node
  the runner still shares it with the system under test. Requests equal to
  limits makes the pod Guaranteed QoS (last to be eviction-selected, OOM-score
  adjusted), but it does not stop throttling at the limit and does not
  guarantee the pod is never evicted — size the limits for the peak load, and
  check `children_cpu_seconds` and `achieved_concurrency` in the summaries for
  generator starvation or throttling.
- **File descriptors (nofile)**: the nofile limit is a container-runtime /
  node setting, not a pod field — kubelet does not set it per pod, and a
  container may lower but never raise it above the runtime's hard limit. The
  hosted runtime keeps one controller connection per exporter plus one per
  concurrent client operation, so the 100/50/50 run wants comfortable headroom
  above ~150 descriptors; typical runtime defaults cover that easily. Check
  during a run with
  `kubectl exec -n jumpstarter-lab job/overdrive-run -- sh -c 'ulimit -Sn; ulimit -Hn'`
  (`1024`/`4096` is a red flag at this scale), and if a node is tight, ask
  the cluster admin to raise `nofile` in the runtime configuration
  (cri-o `default_ulimits` / containerd NRI) or schedule onto nodes where it
  is already high. There is no in-pod fix.
- **ResourceQuota headroom**: before generating load, the runner compares the
  namespace's ResourceQuotas with the most objects the run has at once
  (`count/clients`, `count/exporters`, `count/leases` and `count/secrets`;
  each client and exporter needs a credential Secret, so the 100/50/50 main
  run peaks at ~150 Secrets). It warns on insufficient headroom and records
  the figures under `quota` in the run summary and in `report.md`; it still
  runs. Churn scenarios can push peak Secret usage above that plan — a cycle
  creates a fresh credential before Kubernetes garbage-collects the previous
  one — so a throttled run shows it in the preflight facts rather than the
  object count. If the warnings appear, raise the namespace quota or shrink
  the load; do not silence them.
- **Security settings**: the Job's `backoffLimit: 0`, the pod and container
  `securityContext` (`runAsNonRoot`, `seccompProfile: RuntimeDefault`,
  `allowPrivilegeEscalation: false`, `capabilities: drop: ["ALL"]`) and the
  read-only PVC reader above are deliberate. The generic-Kubernetes overlay
  only *adds* the numeric identity the kubelet requires; it relaxes nothing.
  Do not relax anything to work around a pull or mount problem — fix the
  image, the volume or the ServiceAccount instead.
