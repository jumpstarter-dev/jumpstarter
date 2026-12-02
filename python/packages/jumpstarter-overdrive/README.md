# jumpstarter-overdrive

Scale and performance tests for Jumpstarter clusters
([JEP-0019](../../../docs/source/contributing/jeps/JEP-0019-scale-performance-testing.md)).

The runner creates clients and exporters in a test namespace, starts a mock
exporter (`jmp run` with a `MockPower` driver) for each exporter, and drives
load through the real controller and router. It needs no hardware and no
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

Exporter configs (they hold tokens) and logs are in a private temporary
directory printed at the end of the run, never in the results.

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
