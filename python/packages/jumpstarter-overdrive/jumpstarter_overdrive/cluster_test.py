import os
import signal
from contextlib import contextmanager
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest
from kubernetes_asyncio.client.exceptions import ApiException

from . import cluster
from .cluster import (
    _REQUIRED_PERMISSIONS,
    REQUEST_TIMEOUT,
    Kube,
    Ledger,
    open_kube,
    stop_orphan,
)
from .config import ClusterConfig


def _kube(api) -> Kube:
    return Kube(SimpleNamespace(api=api), SimpleNamespace(), "perf")  # ty: ignore[invalid-argument-type]


def _custom(plural):
    return ("jumpstarter.dev", "v1alpha1", "perf", plural)


@pytest.mark.anyio
async def test_create_labels_the_object_and_returns_its_uid():
    api = AsyncMock()
    api.create_namespaced_custom_object.return_value = {"metadata": {"uid": "uid-1"}}
    assert await _kube(api).create("exporters", "e1", {"run": "r1"}) == "uid-1"
    api.create_namespaced_custom_object.assert_awaited_once_with(
        *_custom("exporters"),
        {
            "apiVersion": "jumpstarter.dev/v1alpha1",
            "kind": "Exporter",
            "metadata": {"name": "e1", "labels": {"run": "r1"}},
        },
        _request_timeout=REQUEST_TIMEOUT,
    )
    # Without the created object's uid no delete could be UID-preconditioned: fail closed.
    api.create_namespaced_custom_object.return_value = {"metadata": {"uid": None}}
    with pytest.raises(ValueError, match="usable uid"):
        await _kube(api).create("exporters", "e1", {"run": "r1"})


@pytest.mark.anyio
async def test_delete_tolerates_only_not_found():
    api = AsyncMock()
    kube = _kube(api)
    api.delete_namespaced_custom_object.side_effect = ApiException(status=404)
    await kube.delete("clients", "gone")
    api.delete_namespaced_custom_object.assert_awaited_once_with(
        *_custom("clients"), "gone", _request_timeout=REQUEST_TIMEOUT
    )
    api.delete_namespaced_custom_object.side_effect = ApiException(status=403)
    with pytest.raises(ApiException):
        await kube.delete("clients", "c1")


@pytest.mark.anyio
async def test_delete_matching_deletes_leases_first_and_collects_failures():
    api = AsyncMock()
    names = {"exporters": ["e1", "e2"], "clients": ["c1"]}

    async def list_objects(group, version, namespace, plural, *, label_selector, _request_timeout):
        assert label_selector == "run=r1"
        assert _request_timeout == REQUEST_TIMEOUT
        if plural == "leases":
            raise ApiException(status=403, reason="Forbidden")
        return {"items": [{"metadata": {"name": n, "uid": f"uid-{n}"}} for n in names[plural]]}

    async def delete_object(group, version, namespace, plural, name, _request_timeout, body=None):
        if name == "e2":
            raise ApiException(status=500, reason="Internal")
        if name == "c1":
            raise TimeoutError("request timed out")

    api.list_namespaced_custom_object.side_effect = list_objects
    api.delete_namespaced_custom_object.side_effect = delete_object
    failures = await _kube(api).delete_matching("run=r1")
    assert failures == [
        "list leases: Forbidden",
        "delete exporters/e2: Internal",
        "delete clients/c1: TimeoutError: request timed out",
    ]
    assert [c.args[3] for c in api.list_namespaced_custom_object.await_args_list] == ["leases", "exporters", "clients"]
    # Every delete is preconditioned with the listed object's UID, never by name alone.
    assert api.delete_namespaced_custom_object.await_args_list == [
        call(*_custom(plural), name, _request_timeout=REQUEST_TIMEOUT, body={"preconditions": {"uid": f"uid-{name}"}})
        for plural, name in [("exporters", "e1"), ("exporters", "e2"), ("clients", "c1")]
    ]


def _fake_sweep_api(
    leases: dict[str, dict],
    clients: dict[str, dict],
    exporters: list[str] | None = None,
) -> AsyncMock:
    """A list/get/delete API serving the given lease and client objects, keyed by name."""

    api = AsyncMock()
    names = {"leases": list(leases), "exporters": exporters or [], "clients": []}
    api.list_namespaced_custom_object.side_effect = (
        lambda group, version, namespace, plural, *, label_selector, _request_timeout: {
            "items": [
                leases[n] if plural == "leases" else {"metadata": {"name": n, "uid": f"uid-{n}"}} for n in names[plural]
            ]
        }
    )

    async def get_object(group, version, namespace, plural, name, _request_timeout):
        return clients[name]

    api.get_namespaced_custom_object.side_effect = get_object
    api.delete_namespaced_custom_object.return_value = None
    return api


def _lease(client: str, *, name: str = "l1", labels: dict[str, str] | None = None, uid: str | None = None) -> dict:
    return {
        "metadata": {
            "name": name,
            "uid": uid if uid is not None else f"uid-{name}",
            "labels": labels or {"pool": "mine"},
        },
        "spec": {"clientRef": {"name": client}},
    }


@pytest.mark.anyio
async def test_delete_matching_deletes_a_lease_only_if_its_client_is_labeled():
    api = _fake_sweep_api(
        leases={
            "l-foreign": _lease("c-other", name="l-foreign"),
            "l-ours": _lease("c-mine", name="l-ours"),
        },
        clients={
            "c-other": {"metadata": {"labels": {"pool": "another-pool"}}},
            "c-mine": {"metadata": {"labels": {"pool": "mine"}}},
        },
    )
    assert await _kube(api).delete_matching("pool=mine") == []
    # A foreign client's lease carries the labels only because the controller copied them from
    # the request; it is left for its own owner and reported as neither failure nor deletion.
    # Our lease is deleted under its listed snapshot's UID precondition.
    assert api.delete_namespaced_custom_object.await_args_list == [
        call(
            *_custom("leases"),
            "l-ours",
            _request_timeout=REQUEST_TIMEOUT,
            body={"preconditions": {"uid": "uid-l-ours"}},
        )
    ]


@pytest.mark.anyio
async def test_delete_matching_fails_closed_on_leases_it_cannot_attribute():
    # A lease whose client is gone has an unresolved owner: reported, never deleted.
    api = _fake_sweep_api(leases={"l1": _lease("c-gone")}, clients={})

    async def client_not_found(group, version, namespace, plural, name, _request_timeout):
        raise ApiException(status=404)

    api.get_namespaced_custom_object.side_effect = client_not_found
    assert await _kube(api).delete_matching("pool=mine") == [
        "delete leases/l1: ValueError: client c-gone of lease not found; ownership unknown"
    ]
    api.delete_namespaced_custom_object.assert_not_awaited()

    # A lease without a clientRef cannot be attributed either.
    api = _fake_sweep_api(
        leases={"l1": {"metadata": {"name": "l1", "uid": "uid-l1", "labels": {"pool": "mine"}}, "spec": {}}},
        clients={},
    )
    assert await _kube(api).delete_matching("pool=mine") == [
        "delete leases/l1: ValueError: lease has no clientRef name"
    ]
    api.delete_namespaced_custom_object.assert_not_awaited()

    # A listed lease snapshot without the sweep's labels is not ours: skipped.
    api = _fake_sweep_api(leases={"l1": _lease("c-mine", labels={"pool": "another"})}, clients={})
    assert await _kube(api).delete_matching("pool=mine") == []
    api.delete_namespaced_custom_object.assert_not_awaited()

    # A listed object without a usable uid cannot be preconditioned: reported, never deleted.
    api = _fake_sweep_api(leases={"l1": _lease("c-mine", uid="")}, clients={})
    assert await _kube(api).delete_matching("pool=mine") == ["delete leases/l1: ValueError: no usable name or uid"]
    api.delete_namespaced_custom_object.assert_not_awaited()


@pytest.mark.anyio
async def test_delete_matching_never_removes_a_replacement_at_a_listed_name():
    # The object at a listed name was replaced after the listing: the UID precondition fails,
    # the replacement survives, and the sweep reports the name instead of deleting it.
    api = AsyncMock()

    async def list_objects(group, version, namespace, plural, *, label_selector, _request_timeout):
        items = [{"metadata": {"name": "e1", "uid": "uid-listed", "labels": {"run": "r1"}}}]
        return {"items": items if plural == "exporters" else []}

    async def conflict(group, version, namespace, plural, name, _request_timeout, body=None):
        assert body == {"preconditions": {"uid": "uid-listed"}}
        raise ApiException(status=409, reason="Conflict")

    api.list_namespaced_custom_object.side_effect = list_objects
    api.delete_namespaced_custom_object.side_effect = conflict
    assert await _kube(api).delete_matching("run=r1") == ["delete exporters/e1: Conflict"]


@pytest.mark.anyio
async def test_access_policies_lists_every_policy():
    api = AsyncMock()
    api.list_namespaced_custom_object.return_value = {"items": [{"metadata": {"name": "lab-only"}}]}
    assert await _kube(api).access_policies() == ["lab-only"]
    api.list_namespaced_custom_object.assert_awaited_once_with(
        *_custom("exporteraccesspolicies"), label_selector="", _request_timeout=REQUEST_TIMEOUT
    )


@pytest.mark.anyio
async def test_quota_headroom_takes_the_tightest_quota(monkeypatch):
    def quota(hard, used=None):
        return SimpleNamespace(spec=SimpleNamespace(hard=hard), status=SimpleNamespace(used=used) if used else None)

    class FakeCore:
        def __init__(self, api_client):
            assert api_client == "client"

        async def list_namespaced_resource_quota(self, namespace, *, _request_timeout):
            assert (namespace, _request_timeout) == ("perf", REQUEST_TIMEOUT)
            return SimpleNamespace(
                items=[
                    quota({"count/secrets": "1k", "pods": "10"}, {"count/secrets": "990", "pods": "2"}),
                    quota({"count/secrets": "50"}, {"count/secrets": "45"}),
                    # Not yet counted by the quota controller.
                    quota({"count/leases.jumpstarter.dev": "20", "requests.storage": "1Pi"}),
                ]
            )

    monkeypatch.setattr(cluster, "CoreV1Api", FakeCore)
    assert await _kube(SimpleNamespace(api_client="client")).quota_headroom() == {
        "count/secrets": 5,
        "pods": 8,
        "count/leases.jumpstarter.dev": 20,
        "requests.storage": 2**50,
    }


@pytest.mark.anyio
async def test_missing_permissions_reports_denied_reviews(monkeypatch):
    reviews = []
    denied = {("leases", "delete"), ("secrets", "get")}

    class FakeAuthz:
        def __init__(self, api_client):
            assert api_client == "client"

        async def create_self_subject_access_review(self, review, *, _request_timeout):
            assert _request_timeout == REQUEST_TIMEOUT
            attrs = review.spec.resource_attributes
            reviews.append((attrs.namespace, attrs.group, attrs.resource, attrs.verb))
            return SimpleNamespace(status=SimpleNamespace(allowed=(attrs.resource, attrs.verb) not in denied))

    monkeypatch.setattr(cluster, "AuthorizationV1Api", FakeAuthz)
    assert await _kube(SimpleNamespace(api_client="client")).missing_permissions() == ["delete leases", "get secrets"]
    assert reviews == [("perf", *permission) for permission in _REQUIRED_PERMISSIONS]


@pytest.mark.anyio
async def test_open_kube_opens_and_closes_both_apis(monkeypatch):
    opened = []

    class FakeApi:
        def __init__(self, namespace, kubeconfig, context):
            self.args = (namespace, kubeconfig, context)
            self.api = f"{type(self).__name__}-api"
            self.closed = False
            opened.append(self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            self.closed = True

    monkeypatch.setattr(cluster, "ClientsV1Alpha1Api", type("Clients", (FakeApi,), {}))
    monkeypatch.setattr(cluster, "ExportersV1Alpha1Api", type("Exporters", (FakeApi,), {}))
    async with open_kube(ClusterConfig(context="kind", namespace="perf", kubeconfig="/kc")) as kube:
        assert kube.namespace == "perf"
        assert kube.api == "Clients-api"
        assert (kube.clients, kube.exporters) == tuple(opened)
        assert all(api.args == ("perf", "/kc", "kind") and not api.closed for api in opened)
    assert all(api.closed for api in opened)


def test_ledger_appends_entries(tmp_path):
    ledger = Ledger(tmp_path / "owned.jsonl")
    assert ledger.entries() == []
    ledger.add({"kind": "workdir", "path": "/tmp/x"})
    ledger.add({"kind": "process", "pid": 1, "marker": "m"})
    assert Ledger(ledger.path).entries() == [
        {"kind": "workdir", "path": "/tmp/x"},
        {"kind": "process", "pid": 1, "marker": "m"},
    ]


def test_intent_records_digest_not_nonce(tmp_path, monkeypatch):
    monkeypatch.setattr(cluster, "_proc_identity", lambda: "test-namespace")
    ledger = Ledger(tmp_path / "owned.jsonl")
    entry, env = ledger.process_intent(["python", "-m", "example"])
    nonce = env[cluster._NONCE_ENV]
    assert ledger.entries() == [entry]
    assert entry["version"] == 1 and entry["uid"] == os.geteuid()
    assert entry["nonce_sha256"] == sha256(nonce.encode()).hexdigest()
    assert nonce not in ledger.path.read_text()
    assert ledger.process_intent(entry["argv"])[1][cluster._NONCE_ENV] != nonce


@pytest.mark.anyio
async def test_owned_lease_delete_has_uid_precondition():
    api = AsyncMock()
    api.get_namespaced_custom_object.return_value = {"metadata": {"labels": {"pool": "mine"}, "uid": "uid-1"}}
    kube = _kube(api)
    with pytest.raises(cluster.NotOwnedError, match="not owned"):
        await kube.owned_uid("leases", "l1", {"pool": "other"})
    uid = await kube.owned_uid("leases", "l1", {"pool": "mine"})
    assert uid == "uid-1"
    await kube.delete("leases", "l1", uid=uid)
    assert api.delete_namespaced_custom_object.call_args.kwargs["body"] == {"preconditions": {"uid": "uid-1"}}
    # A malformed object without a usable uid is not ownership and must not read as a foreign
    # object either: it raises a plain ValueError, which callers treat as unknown (fail closed).
    api.get_namespaced_custom_object.return_value = {"metadata": {"labels": {"pool": "mine"}, "uid": None}}
    with pytest.raises(ValueError, match="usable uid") as unreadable:
        await kube.owned_uid("leases", "l1", {"pool": "mine"})
    assert not isinstance(unreadable.value, cluster.NotOwnedError)


@pytest.mark.parametrize("changed", [None, "nonce", "uid", "argv", "stale"])
def test_match_revalidates_exact_launch(tmp_path, monkeypatch, changed):
    monkeypatch.setattr(cluster, "_exited", lambda fd: changed == "stale")
    (tmp_path / "status").write_text(f"Uid:\t123\t{0 if changed == 'uid' else 123}\n")
    (tmp_path / "cmdline").write_bytes(b"python\0path\0" if changed != "argv" else b"python\0path-other\0")
    value = b"different" if changed == "nonce" else b"unit-test"
    (tmp_path / "environ").write_bytes(cluster._NONCE_ENV.encode() + b"=" + value + b"\0")
    entry = {"uid": 123, "argv": ["python", "path"], "nonce_sha256": sha256(b"unit-test").hexdigest()}
    assert cluster._matches(tmp_path, entry, 123) == (changed is None)


@pytest.mark.anyio
@pytest.mark.parametrize("parent_alive", [False, True])
async def test_stop_orphan_rescans_for_replacement(tmp_path, monkeypatch, parent_alive):
    monkeypatch.setattr(cluster, "_proc_identity", lambda: "test-namespace")
    entry, _ = Ledger(tmp_path / "owned.jsonl").process_intent(["python"])
    monkeypatch.setattr(os, "pidfd_open", lambda pid: None, raising=False)
    inventories = iter([[(tmp_path, 1)], [(tmp_path, 2)], [], []] if parent_alive else [[(tmp_path, 2)], [], []])

    @contextmanager
    def owned(intent):
        assert intent == entry
        yield next(inventories)

    sent = []
    monkeypatch.setattr(cluster, "_owned_processes", owned)
    monkeypatch.setattr(cluster, "_matches", lambda path, intent, fd: True)
    monkeypatch.setattr(cluster, "_exited", lambda fd: True)
    monkeypatch.setattr(signal, "pidfd_send_signal", lambda fd, sig: sent.append((fd, sig)), raising=False)
    assert await stop_orphan(entry)
    assert sent == [(fd, signal.SIGTERM) for fd in ([1, 2] if parent_alive else [2])]


@pytest.mark.anyio
async def test_stop_orphan_rejects_legacy_and_unavailable_provenance(tmp_path, monkeypatch):
    monkeypatch.setattr(cluster, "_proc_identity", lambda: "test-namespace")
    entry, _ = Ledger(tmp_path / "owned.jsonl").process_intent(["python"])
    monkeypatch.delattr(os, "pidfd_open", raising=False)
    assert not await stop_orphan(entry)
    assert not await stop_orphan({"kind": "process", "pid": 42, "marker": "legacy"})
