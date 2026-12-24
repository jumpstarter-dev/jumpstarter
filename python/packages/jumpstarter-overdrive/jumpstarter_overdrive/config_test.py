import pytest
from pydantic import ValidationError

from .config import Load, RunConfig, parse_duration
from .runner import RunError, select_scenarios
from .scenarios.lease_scheduling import LeaseSchedulingLoad


@pytest.mark.parametrize("field", ["warmup", "duration", "operation_timeout"])
@pytest.mark.parametrize("value", [float("inf"), float("nan"), float("-inf")])
def test_duration_must_be_finite(field, value):
    with pytest.raises(ValidationError):
        Load.model_validate({field: value})


@pytest.mark.parametrize(
    ("value", "seconds"), [("500ms", 0.5), ("10s", 10), ("2m", 120), ("1h", 3600), ("3", 3), (4, 4)]
)
def test_parse_duration(value, seconds):
    assert parse_duration(value) == seconds


def test_parse_duration_rejects_garbage():
    with pytest.raises(ValueError, match="invalid duration"):
        parse_duration("10 parsecs")


def test_ranges_advance_together_and_fixed_values_repeat():
    load = LeaseSchedulingLoad.model_validate(
        {
            "exporters": {"min": 20, "max": 100, "step": 20},
            "clients": {"min": 10, "max": 50, "step": 10},
            "concurrent_leases": 10,
            "hold": "500ms",
        }
    )
    steps = load.steps()
    assert [(s.n("exporters"), s.n("clients"), s.n("concurrent_leases")) for s in steps] == [
        (20, 10, 10),
        (40, 20, 10),
        (60, 30, 10),
        (80, 40, 10),
        (100, 50, 10),
    ]
    assert all(s.hold == 0.5 and s.duration == 60 and s.repetitions == 3 for s in steps)


def test_range_stops_at_last_value_within_max():
    load = LeaseSchedulingLoad.model_validate(
        {"exporters": {"min": 10, "max": 55, "step": 10}, "clients": 10, "concurrent_leases": 10}
    )
    assert [s.n("exporters") for s in load.steps()] == [10, 20, 30, 40, 50]


def test_fixed_only_load_is_one_step():
    load = LeaseSchedulingLoad.model_validate({"exporters": 2, "clients": 1, "concurrent_leases": 1})
    assert len(load.steps()) == 1


@pytest.mark.parametrize(
    "load",
    [
        {"exporters": {"min": 10, "max": 50, "step": 10}, "clients": {"min": 10, "max": 20, "step": 10}},
        {"exporters": {"min": 50, "max": 10, "step": 10}, "clients": 10},
        {"exporters": {"min": 10, "max": 50, "step": 0}, "clients": 10},
        {"exporters": 0, "clients": 10},
    ],
)
def test_invalid_ranges(load):
    with pytest.raises(ValidationError):
        LeaseSchedulingLoad.model_validate({"concurrent_leases": 10, **load})


def test_capacity_checked_for_every_step():
    with pytest.raises(ValidationError, match="at least as many exporters and clients"):
        LeaseSchedulingLoad.model_validate(
            {"exporters": 20, "clients": 20, "concurrent_leases": {"min": 10, "max": 30, "step": 10}}
        )


def test_unknown_load_keys_rejected():
    with pytest.raises(ValidationError):
        LeaseSchedulingLoad.model_validate({"exporters": 1, "clients": 1, "concurrent_leases": 1, "exporter": 2})


def test_unexpanded_range_is_not_a_number():
    load = LeaseSchedulingLoad.model_validate(
        {"exporters": {"min": 1, "max": 2, "step": 1}, "clients": 1, "concurrent_leases": 1}
    )
    with pytest.raises(TypeError):
        load.n("exporters")


def _config(**scenarios):
    return RunConfig.model_validate(
        {
            "cluster": {"context": "kind-jumpstarter", "namespace": "perf"},
            "scenarios": {name: {"load": load} for name, load in scenarios.items()},
        }
    )


SMALL = {"exporters": 2, "clients": 1, "concurrent_leases": 1}


def test_filters():
    config = _config(**{"lease-scheduling": SMALL})
    assert [s.name for s, _ in select_scenarios(config, (), ())] == ["lease-scheduling"]
    assert [s.name for s, _ in select_scenarios(config, ("lease-scheduling",), ())] == ["lease-scheduling"]
    with pytest.raises(RunError, match="no scenarios selected"):
        select_scenarios(config, (), ("lease-scheduling",))
    with pytest.raises(RunError, match="unknown scenario"):
        select_scenarios(config, ("no-such-scenario",), ())


def test_invalid_scenario_load_reported_before_running():
    config = _config(**{"lease-scheduling": {"exporters": 1, "clients": 1, "concurrent_leases": 2}})
    with pytest.raises(RunError, match="lease-scheduling"):
        select_scenarios(config, (), ())


def test_cluster_context_is_required(monkeypatch):
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    with pytest.raises(ValidationError):
        RunConfig.model_validate({"cluster": {"namespace": "perf"}, "scenarios": {}})


def test_cluster_context_optional_only_in_a_pod(monkeypatch):
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    with pytest.raises(ValidationError, match="context is required outside a Kubernetes pod"):
        RunConfig.model_validate({"cluster": {"namespace": "perf"}, "scenarios": {}})
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    config = RunConfig.model_validate({"cluster": {"namespace": "perf"}, "scenarios": {}})
    assert (config.cluster.context, config.cluster.kubeconfig) == (None, None)


@pytest.mark.parametrize("context", ["", "   ", "\t\n"])
def test_blank_context_rejected(context):
    with pytest.raises(ValidationError, match="context must not be empty"):
        RunConfig.model_validate({"cluster": {"context": context, "namespace": "perf"}, "scenarios": {}})


def test_blank_context_rejected_with_kubeconfig():
    with pytest.raises(ValidationError, match="context must not be empty"):
        RunConfig.model_validate(
            {"cluster": {"context": " ", "namespace": "perf", "kubeconfig": "kubeconfig"}, "scenarios": {}}
        )


@pytest.mark.parametrize(
    "cluster",
    [
        {"namespace": "perf", "kubeconfig": "kubeconfig"},
        {"context": "c", "namespace": "perf", "kubeconfig": None, "extra": 1},
    ],
)
def test_invalid_cluster_configs(cluster):
    with pytest.raises(ValidationError):
        RunConfig.model_validate({"cluster": cluster, "scenarios": {}})


def test_kubeconfig_still_wins_over_service_account(monkeypatch):
    """A named kubeconfig/context stays explicit even inside a pod."""
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    config = RunConfig.model_validate(
        {"cluster": {"context": "admin", "namespace": "perf", "kubeconfig": "kubeconfig"}, "scenarios": {}}
    )
    assert (config.cluster.context, config.cluster.kubeconfig) == ("admin", "kubeconfig")


def test_mock_exporters_default_to_hosted():
    config = _config()
    assert (config.mock_exporters.runtime, config.mock_exporters.per_host) == ("hosted", 25)


@pytest.mark.parametrize("mock_exporters", [{"runtime": "thread"}, {"per_host": 0}, {"perhost": 10}])
def test_invalid_mock_exporters(mock_exporters):
    with pytest.raises(ValidationError):
        RunConfig.model_validate(
            {"cluster": {"context": "c", "namespace": "perf"}, "scenarios": {}, "mock_exporters": mock_exporters}
        )


def test_timing_defaults():
    load = Load()
    assert (load.warmup, load.duration, load.repetitions, load.operation_timeout) == (10, 60, 3, 30)


def _example_docs():
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parent.parent / "examples" / "in-cluster"

    def load_all(name):
        return [doc for doc in yaml.safe_load_all((root / name).read_text()) if doc]

    return {
        "base": load_all("in-cluster.yaml"),
        "optional": load_all("monitoring-rbac.yaml"),
        "kustomization": yaml.safe_load((root / "kustomization.yaml").read_text()),
        "patch": yaml.safe_load((root / "vanilla-kubernetes-patch.yaml").read_text()),
    }


def _by_kind(docs, kind):
    return [doc for doc in docs if doc.get("kind") == kind]


def test_in_cluster_example_manifest_contract():
    """The shipped example is one contract: RBAC, service account, PVC and overlay agree with each other."""
    import yaml

    from .cluster import _REQUIRED_PERMISSIONS

    def covers(rules, group, resource, verb):
        return any(
            group in rule["apiGroups"] and resource in rule["resources"] and verb in rule["verbs"] for rule in rules
        )

    docs = _example_docs()
    base, optional = docs["base"], docs["optional"]
    service_account = _by_kind(base, "ServiceAccount")[0]
    role = _by_kind(base, "Role")[0]
    binding = _by_kind(base, "RoleBinding")[0]
    config_map = _by_kind(base, "ConfigMap")[0]
    pvc = _by_kind(base, "PersistentVolumeClaim")[0]
    job = _by_kind(base, "Job")[0]

    # The base Role covers every permission the runner requires; pods/proxy
    # lives only in the optional namespaced controller-metrics grant (get only).
    missing = [permission for permission in _REQUIRED_PERMISSIONS if not covers(role["rules"], *permission)]
    assert not missing
    assert covers(role["rules"], "", "pods", "list")
    assert not any("pods/proxy" in rule["resources"] for rule in role["rules"])
    proxy = _by_kind(optional, "Role")[0]
    assert proxy["rules"] == [{"apiGroups": [""], "resources": ["pods/proxy"], "verbs": ["get"]}]
    proxy_binding = _by_kind(optional, "RoleBinding")[0]
    assert proxy_binding["roleRef"]["name"] == proxy["metadata"]["name"]
    assert proxy_binding["subjects"] == [{"kind": "ServiceAccount", "name": service_account["metadata"]["name"]}]

    # One service account: the Job runs it, the RoleBinding grants the Role to it.
    pod = job["spec"]["template"]["spec"]
    sa_name = service_account["metadata"]["name"]
    assert pod["serviceAccountName"] == sa_name
    assert binding["subjects"] == [{"kind": "ServiceAccount", "name": sa_name}]
    assert binding["roleRef"]["name"] == role["metadata"]["name"]

    # The overlay patches that Job and nothing else; the PVC is what the run writes.
    assert "in-cluster.yaml" in docs["kustomization"]["resources"]
    assert (docs["patch"]["kind"], docs["patch"]["metadata"]["name"]) == (job["kind"], job["metadata"]["name"])
    perf = yaml.safe_load(config_map["data"]["perf.yaml"])
    mount = next(mount for mount in pod["containers"][0]["volumeMounts"] if mount["name"] == "results")
    volume = next(volume for volume in pod["volumes"] if volume["name"] == "results")
    assert mount["mountPath"] == perf["output"]
    assert volume["persistentVolumeClaim"]["claimName"] == pvc["metadata"]["name"]

    # The optional cluster-scoped bindings name the service account in the namespace the run targets.
    for cluster_binding in _by_kind(optional, "ClusterRoleBinding"):
        for subject in cluster_binding["subjects"]:
            assert subject["namespace"] == perf["cluster"]["namespace"]


def test_in_cluster_example_manifests_and_run_config(monkeypatch):
    """The shipped example parses, embeds a valid main run config, and keeps its security settings."""
    import yaml

    docs = _example_docs()
    # The generic-Kubernetes overlay only *adds* the numeric identity the kubelet requires.
    patched = docs["patch"]["spec"]["template"]["spec"]["securityContext"]
    assert set(patched) == {"runAsUser", "runAsGroup", "fsGroup", "fsGroupChangePolicy"}
    assert patched["runAsUser"] == patched["runAsGroup"] == patched["fsGroup"] == 65534
    config_map = next(doc for doc in docs["base"] if doc.get("kind") == "ConfigMap")
    perf = yaml.safe_load(config_map["data"]["perf.yaml"])
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    config = RunConfig.model_validate(perf)
    load = LeaseSchedulingLoad.model_validate(config.scenarios["lease-scheduling"].load)
    assert (load.exporters, load.clients, load.concurrent_leases) == (100, 50, 50)
    assert config.cluster.context is None and config.cluster.kubeconfig is None

    job = next(doc for doc in docs["base"] if doc.get("kind") == "Job")
    pod = job["spec"]["template"]["spec"]
    container = pod["containers"][0]
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
    assert container["securityContext"]["allowPrivilegeEscalation"] is False
    assert container["securityContext"]["capabilities"]["drop"] == ["ALL"]
