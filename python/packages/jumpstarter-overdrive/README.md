# jumpstarter-overdrive

Scale and performance tests for Jumpstarter clusters
([JEP-0019](../../../docs/source/contributing/jeps/JEP-0019-scale-performance-testing.md)).

The runner creates clients and exporters in a test namespace, starts a mock
exporter (a real exporter with `MockPower` and `EchoNetwork` drivers) for each
exporter, and drives load through the real controller and router. It needs no
hardware and no
controller changes.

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

Ranges advance together, so every range in a scenario must produce the same
number of steps. Each step and repetition gets fresh clients and exporters.
Setup and cleanup happen outside the measurement window.

## Mock exporters

`runtime: hosted` (the default) runs up to `per_host` exporters in one host
process (`python -m jumpstarter_overdrive.host`), each through the same
exporter code as `jmp run`, stopping with unregistration as `jmp run` does on
SIGTERM. Hosts start as needed. A full host takes about 130 MiB, about 5 MiB
per exporter, so one machine can run hundreds.

`runtime: process` runs one `jmp run` per exporter, with its supervisor and
forked child (about 240 MiB each, so about 60 per machine). Use it to check
that hosted results match real exporters.

Hosted exporters differ from `jmp run` in ways that matter at the edges:

- They share one event loop and CPU core per host, so a busy host can add
  latency. Watch host CPU, or lower `per_host`.
- Each exporter session adds a handler to the process-wide root logger, so
  exporters in one host would capture each other's logs. Hosts keep the root
  logger at WARNING, which drops most records before any handler. Exporters
  therefore send almost no logs to clients or telemetry, and drivers that set
  their own log level still reach every handler.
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
Secret is not timed. Clients have no finalizer, so `delete_ms` is API server
time; the Secret is garbage-collected afterwards and not timed.

`exporter-churn` runs `concurrent_exporters` closed-loop workers. Each cycle
creates an Exporter, starts its mock runtime, waits until it is available,
stops the runtime and deletes the Exporter, without leases:

| Field | From | To |
| --- | --- | --- |
| `create_ms` | before the Exporter create call | exporter shows a credential |
| `runtime_start_ms` | runtime start call | call returns |
| `available_ms` | runtime start call | exporter reports `Available` and is `Online` |
| `disconnect_ms` | runtime stop call | exporter is `Offline` and no longer `Registered` |
| `delete_ms` | Exporter object delete call | deletion observed |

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
`Offline`, then unregisters, which drops the `Registered` condition. The time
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

Each measured cycle is one echo of `payload_bytes` random bytes on the
worker's session, checked byte for byte:

| Field | From | To |
| --- | --- | --- |
| `rtt_ms` | before sending the payload | whole payload received back |
| `bytes` | | bytes sent plus received (2 x `payload_bytes`) |
| `reconnect_ms` | before reconnecting | session connected again |

The summary adds the repetition's total `bytes` and `bytes_per_second` over the
measurement window. A failed echo (broken stream, timeout, mismatch) is an
error; the worker's next cycle reconnects on the same lease and records
`reconnect_ms`. Sessions close and leases are released after the window, also
on failure or interrupt.

If a watch has to re-list (its resource version expired), states seen only in
the re-list are counted as `unobserved` rather than given a wrong time.

## Results

```text
results/<run-id>/
  config.yaml   summary.json   owned.jsonl
  scenarios/<scenario>/step-001/
    load.json
    repetition-001/summary.json
    repetition-001/operations.jsonl
```

Exporter configs (they hold tokens) and logs (one per host, or one per
exporter in process mode) are in a private temporary directory printed at the
end of the run, never in the results.

## Permissions

The kube context needs, in the test namespace: create/get/list/watch/delete on
`clients` and `exporters`, get/list/watch/delete on `leases`, list on
`exporteraccesspolicies`, and get on `secrets` and `configmaps`. The runner
checks this before generating load.

## Namespace

The controller manages a single namespace, so the test namespace is the
controller's own. Run labels keep tests apart from other users: leases only
select the run's exporters, and cleanup only deletes the run's objects. The
controller's load is shared, though, so other activity in the namespace affects
results and vice versa.

The runner refuses namespaces that contain exporter access policies: with any
policy present, the controller denies clients that no policy matches, which
includes the test clients.
