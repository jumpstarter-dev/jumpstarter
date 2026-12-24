import os
import signal
from contextlib import contextmanager
from hashlib import sha256
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, call, patch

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
    names = {"leases": [], "exporters": ["e1", "e2"], "clients": ["c1"]}

    async def list_objects(group, version, namespace, plural, *, label_selector, _request_timeout):
        assert label_selector in ("run=r1", "")
        assert _request_timeout == REQUEST_TIMEOUT
        # A transient failure of the sweep's own lease listing; the dependency check lists again.
        if plural == "leases" and label_selector == "run=r1":
            raise ApiException(status=403, reason="Forbidden")
        return {"items": [{"metadata": {"name": n, "uid": f"uid-{n}"}} for n in names[plural]]}

    async def get_object(group, version, namespace, plural, name, _request_timeout):
        raise ApiException(status=404)  # a deleted object is gone, the way the API server sees it

    async def delete_object(group, version, namespace, plural, name, _request_timeout, body=None):
        if name == "e2":
            raise ApiException(status=500, reason="Internal")
        if name == "c1":
            raise TimeoutError("request timed out")

    api.list_namespaced_custom_object.side_effect = list_objects
    api.get_namespaced_custom_object.side_effect = get_object
    api.delete_namespaced_custom_object.side_effect = delete_object
    failures = await _kube(api).delete_matching("run=r1")
    assert failures == [
        "list leases: Forbidden",
        "delete exporters/e2: Internal",
    ]
    # After listing its own objects the sweep lists every lease in the namespace before any
    # exporter delete: an exporter a lease still references cascades its deletion to that lease.
    assert [(c.args[3], c.kwargs["label_selector"]) for c in api.list_namespaced_custom_object.await_args_list] == [
        ("leases", "run=r1"),
        ("exporters", "run=r1"),
        ("leases", ""),
        ("clients", "run=r1"),
    ]
    # Listing leases failed, so no client is deleted: any of them may be a stranded lease's owner,
    # and a kept client is evidence, not a failure.
    assert api.delete_namespaced_custom_object.await_args_list == [
        call(*_custom(plural), name, _request_timeout=REQUEST_TIMEOUT, body={"preconditions": {"uid": f"uid-{name}"}})
        for plural, name in [("exporters", "e1"), ("exporters", "e2")]
    ]


def _fake_sweep_api(
    leases: dict[str, dict],
    clients: dict[str, dict],
    exporters: list[str] | None = None,
    selected: list[str] | None = None,
) -> AsyncMock:
    """A list/get/delete API serving the given lease and client objects, keyed by name.

    ``selected`` are the clients the sweep's label selector returns (its labeled clients). A
    deleted lease or client reads as gone, the way the API server sees it once its deletion
    completes.
    """

    api = AsyncMock()
    names = {"leases": list(leases), "exporters": exporters or [], "clients": selected or []}
    api.list_namespaced_custom_object.side_effect = (
        lambda group, version, namespace, plural, *, label_selector, _request_timeout: {
            "items": [
                leases[n] if plural == "leases" else {"metadata": {"name": n, "uid": f"uid-{n}"}} for n in names[plural]
            ]
        }
    )
    remaining = set(leases)
    deleted: set[tuple[str, str]] = set()  # what a delete removed, the way the API server sees it

    async def get_object(group, version, namespace, plural, name, _request_timeout):
        if (plural, name) in deleted:
            raise ApiException(status=404)
        if plural == "leases":
            if name not in remaining:
                raise ApiException(status=404)
            return leases[name]
        return clients[name]

    async def delete_object(group, version, namespace, plural, name, _request_timeout, body=None):
        deleted.add((plural, name))
        if plural == "leases":
            remaining.discard(name)

    api.get_namespaced_custom_object.side_effect = get_object
    api.delete_namespaced_custom_object.side_effect = delete_object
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
        selected=["c-mine"],
    )
    assert await _kube(api).delete_matching("pool=mine") == []
    # A foreign client's lease carries the labels only because the controller copied them from
    # the request; it is left for its own owner and reported as neither failure nor deletion.
    # Our lease is deleted under its listed snapshot's UID precondition, and a lease that
    # deleted cleanly does not protect its client: the sweep removes that too.
    assert api.delete_namespaced_custom_object.await_args_list == [
        call(
            *_custom("leases"),
            "l-ours",
            _request_timeout=REQUEST_TIMEOUT,
            body={"preconditions": {"uid": "uid-l-ours"}},
        ),
        call(
            *_custom("clients"),
            "c-mine",
            _request_timeout=REQUEST_TIMEOUT,
            body={"preconditions": {"uid": "uid-c-mine"}},
        ),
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
async def test_delete_matching_keeps_the_client_of_a_lease_it_could_not_attribute():
    # The lease's ownership read failed, so the lease stays: its client is the evidence a later
    # sweep needs to retry it, and deleting that client would strand the lease forever.
    api = _fake_sweep_api(leases={"l1": _lease("c-mine")}, clients={}, selected=["c-mine", "c-other"])

    async def client_not_found(group, version, namespace, plural, name, _request_timeout):
        raise ApiException(status=404)

    api.get_namespaced_custom_object.side_effect = client_not_found
    assert await _kube(api).delete_matching("pool=mine") == [
        "delete leases/l1: ValueError: client c-mine of lease not found; ownership unknown"
    ]
    # Only the named client is kept; unrelated clients of the sweep still delete, preconditioned.
    assert api.delete_namespaced_custom_object.await_args_list == [
        call(
            *_custom("clients"),
            "c-other",
            _request_timeout=REQUEST_TIMEOUT,
            body={"preconditions": {"uid": "uid-c-other"}},
        )
    ]


@pytest.mark.anyio
async def test_delete_matching_keeps_the_client_of_a_lease_it_could_not_delete():
    api = _fake_sweep_api(
        leases={"l1": _lease("c-mine")},
        clients={"c-mine": {"metadata": {"labels": {"pool": "mine"}}}},
        selected=["c-mine", "c-other"],
    )
    delete = api.delete_namespaced_custom_object.side_effect

    async def conflict(group, version, namespace, plural, name, _request_timeout, body=None):
        if plural == "leases":
            raise ApiException(status=409, reason="Conflict")
        await delete(group, version, namespace, plural, name, _request_timeout, body=body)

    api.delete_namespaced_custom_object.side_effect = conflict
    assert await _kube(api).delete_matching("pool=mine") == ["delete leases/l1: Conflict"]
    assert api.delete_namespaced_custom_object.await_args_list == [
        call(
            *_custom("leases"),
            "l1",
            _request_timeout=REQUEST_TIMEOUT,
            body={"preconditions": {"uid": "uid-l1"}},
        ),
        call(
            *_custom("clients"),
            "c-other",
            _request_timeout=REQUEST_TIMEOUT,
            body={"preconditions": {"uid": "uid-c-other"}},
        ),
    ]


@pytest.mark.anyio
async def test_delete_matching_keeps_all_clients_for_a_lease_without_a_client_ref():
    # The failing lease's owner cannot be named, so every selected client stays as evidence.
    api = _fake_sweep_api(
        leases={"l1": {"metadata": {"name": "l1", "uid": "uid-l1", "labels": {"pool": "mine"}}, "spec": {}}},
        clients={},
        selected=["c1"],
    )
    assert await _kube(api).delete_matching("pool=mine") == [
        "delete leases/l1: ValueError: lease has no clientRef name"
    ]
    api.delete_namespaced_custom_object.assert_not_awaited()


@pytest.mark.anyio
async def test_an_accepted_lease_delete_keeps_the_client_until_the_lease_is_gone():
    # Kubernetes can accept a delete while a finalizer retains the lease under the same UID:
    # the lease's client stays as retry evidence, and a later sweep can complete the cleanup.
    api = AsyncMock()
    lease = _lease("c-mine")
    objects = {
        ("leases", "l1"): lease,
        ("clients", "c-mine"): {"metadata": {"name": "c-mine", "uid": "uid-c-mine", "labels": {"pool": "mine"}}},
    }
    finalizer = True  # retains the lease after an accepted delete

    async def list_objects(group, version, namespace, plural, *, label_selector, _request_timeout):
        return {"items": [obj for (p, _), obj in objects.items() if p == plural]}

    async def get_object(group, version, namespace, plural, name, _request_timeout):
        if (plural, name) not in objects:
            raise ApiException(status=404)
        return objects[(plural, name)]

    async def delete_object(group, version, namespace, plural, name, _request_timeout, body=None):
        if plural == "leases" and finalizer:
            return  # the delete is accepted, but the finalizer retains the object
        objects.pop((plural, name), None)

    api.list_namespaced_custom_object.side_effect = list_objects
    api.get_namespaced_custom_object.side_effect = get_object
    api.delete_namespaced_custom_object.side_effect = delete_object
    kube = _kube(api)

    assert await kube.delete_matching("pool=mine") == [
        "delete leases/l1: ValueError: still present after the delete was accepted"
    ]
    # The retained lease's client is kept — deleting it would strand the lease — and the lease
    # delete is the only delete the first sweep attempted.
    assert api.delete_namespaced_custom_object.await_args_list == [
        call(*_custom("leases"), "l1", _request_timeout=REQUEST_TIMEOUT, body={"preconditions": {"uid": "uid-l1"}})
    ]

    # The finalizer lets go: the next sweep confirms disappearance by identity and completes.
    finalizer = False
    assert await kube.delete_matching("pool=mine") == []
    assert api.delete_namespaced_custom_object.await_args_list == [
        call(*_custom("leases"), "l1", _request_timeout=REQUEST_TIMEOUT, body={"preconditions": {"uid": "uid-l1"}}),
        call(*_custom("leases"), "l1", _request_timeout=REQUEST_TIMEOUT, body={"preconditions": {"uid": "uid-l1"}}),
        call(
            *_custom("clients"),
            "c-mine",
            _request_timeout=REQUEST_TIMEOUT,
            body={"preconditions": {"uid": "uid-c-mine"}},
        ),
    ]


@pytest.mark.anyio
async def test_a_malformed_lease_listing_keeps_the_clients():
    # A listing that cannot be recognized cannot prove the leases absent, so it is a listing
    # failure: no client is deleted on the word of a response with no items.
    api = AsyncMock()

    async def list_objects(group, version, namespace, plural, *, label_selector, _request_timeout):
        if plural == "leases":
            return {"metadata": {"resourceVersion": "1"}}  # items missing
        return {"items": [{"metadata": {"name": "c1", "uid": "uid-c1"}}]} if plural == "clients" else {"items": []}

    api.list_namespaced_custom_object.side_effect = list_objects
    assert await _kube(api).delete_matching("run=r1") == ["list leases: ValueError: malformed leases listing response"]
    api.delete_namespaced_custom_object.assert_not_awaited()


def _owner_ref(uid: str, name: str) -> dict:
    return {"apiVersion": "jumpstarter.dev/v1alpha1", "kind": "Exporter", "name": name, "uid": uid, "controller": True}


@pytest.mark.anyio
async def test_delete_matching_keeps_an_exporter_a_foreign_lease_still_references():
    # The lease reconciler points every lease's controller reference at its exporter, so a
    # foreign lease outside the sweep's labels can depend on a labeled exporter: deleting the
    # exporter would cascade to the lease, so it is kept and reported instead.
    api = AsyncMock()
    objects: dict[tuple[str, str], dict[str, Any]] = {
        ("leases", "l-ours"): {
            "metadata": {
                "name": "l-ours",
                "uid": "uid-l-ours",
                "labels": {"pool": "mine"},
                "ownerReferences": [_owner_ref("uid-e2", "e2")],
            },
            "spec": {"clientRef": {"name": "c-mine"}},
        },
        ("leases", "l-owner-ref"): {
            "metadata": {
                "name": "l-owner-ref",
                "uid": "uid-l-owner-ref",
                "labels": {"pool": "another"},
                "ownerReferences": [_owner_ref("uid-e1", "e1")],
            },
            "spec": {"clientRef": {"name": "c-other"}},
        },
        # Assigned but not yet owned: the reconciler persists status.exporterRef in a separate
        # update before the owner reference, so the name alone must block the delete.
        ("leases", "l-assigned"): {
            "metadata": {"name": "l-assigned", "uid": "uid-l-assigned", "labels": {"pool": "another"}},
            "status": {"exporterRef": {"name": "e3"}},
        },
        # Pinned in spec: the scheduler binds a pinned lease to exactly that exporter.
        ("leases", "l-pinned"): {
            "metadata": {"name": "l-pinned", "uid": "uid-l-pinned", "labels": {"pool": "another"}},
            "spec": {"exporterRef": {"name": "e4"}},
        },
        ("exporters", "e1"): {"metadata": {"name": "e1", "uid": "uid-e1", "labels": {"pool": "mine"}}},
        ("exporters", "e2"): {"metadata": {"name": "e2", "uid": "uid-e2", "labels": {"pool": "mine"}}},
        ("exporters", "e3"): {"metadata": {"name": "e3", "uid": "uid-e3", "labels": {"pool": "mine"}}},
        ("exporters", "e4"): {"metadata": {"name": "e4", "uid": "uid-e4", "labels": {"pool": "mine"}}},
        ("clients", "c-mine"): {"metadata": {"name": "c-mine", "uid": "uid-c-mine", "labels": {"pool": "mine"}}},
    }

    async def list_objects(group, version, namespace, plural, *, label_selector, _request_timeout):
        # The sweep's own listing is label-filtered; the dependency check lists every lease.
        items = [
            obj
            for (p, _), obj in objects.items()
            if p == plural and (label_selector == "" or (obj["metadata"].get("labels") or {}).get("pool") == "mine")
        ]
        return {"items": items}

    async def get_object(group, version, namespace, plural, name, _request_timeout):
        if (plural, name) not in objects:
            raise ApiException(status=404)
        return objects[(plural, name)]

    async def delete_object(group, version, namespace, plural, name, _request_timeout, body=None):
        objects.pop((plural, name), None)

    api.list_namespaced_custom_object.side_effect = list_objects
    api.get_namespaced_custom_object.side_effect = get_object
    api.delete_namespaced_custom_object.side_effect = delete_object
    assert await _kube(api).delete_matching("pool=mine") == [
        "keep exporters/e1: a lease still references it",
        "keep exporters/e3: a lease still references it",
        "keep exporters/e4: a lease still references it",
    ]
    # Our own lease deleted cleanly, so its exporter is free to go; every foreign dependent
    # kind — owner reference, assigned status name, pinned spec name — keeps its exporter.
    assert api.delete_namespaced_custom_object.await_args_list == [
        call(
            *_custom("leases"),
            "l-ours",
            _request_timeout=REQUEST_TIMEOUT,
            body={"preconditions": {"uid": "uid-l-ours"}},
        ),
        call(
            *_custom("exporters"),
            "e2",
            _request_timeout=REQUEST_TIMEOUT,
            body={"preconditions": {"uid": "uid-e2"}},
        ),
        call(
            *_custom("clients"),
            "c-mine",
            _request_timeout=REQUEST_TIMEOUT,
            body={"preconditions": {"uid": "uid-c-mine"}},
        ),
    ]


@pytest.mark.anyio
async def test_delete_matching_fails_closed_on_malformed_dependency_data():
    # A dependency field that cannot be read cannot confirm a safe delete: the check fails
    # closed, keeps every exporter and reports, instead of reading damage as no dependency.
    shapes = [
        ({"metadata": {"name": "l1", "uid": "uid-l1"}, "status": "pending"}, "malformed lease status"),
        (
            {"metadata": {"name": "l1", "uid": "uid-l1", "ownerReferences": "ref"}},
            "malformed ownerReferences",
        ),
        (
            {"metadata": {"name": "l1", "uid": "uid-l1", "ownerReferences": [{"name": "e1"}]}},
            "owner reference without a usable uid",
        ),
        ({"metadata": {"name": "l1", "uid": "uid-l1"}, "status": {"exporterRef": {}}}, "malformed status.exporterRef"),
    ]
    for malformed, message in shapes:
        api = AsyncMock()

        async def list_objects(group, version, namespace, plural, *, label_selector, _request_timeout, lease=malformed):
            if plural == "leases":
                return {"items": [lease]}
            if plural == "exporters":
                return {"items": [{"metadata": {"name": "e1", "uid": "uid-e1", "labels": {"run": "r1"}}}]}
            return {"items": []}

        api.list_namespaced_custom_object.side_effect = list_objects
        assert await _kube(api).delete_matching("run=r1") == [
            f"list leases for the exporter dependency check: ValueError: {message} in the dependency listing"
        ]
        api.delete_namespaced_custom_object.assert_not_awaited()


@pytest.mark.anyio
async def test_delete_matching_keeps_every_exporter_when_the_dependency_listing_fails():
    # A lease listing that cannot be trusted proves nothing about foreign dependents: every
    # exporter is kept and the failure reported, so a later sweep can retry.
    api = AsyncMock()

    async def list_objects(group, version, namespace, plural, *, label_selector, _request_timeout):
        if plural == "leases" and label_selector == "":
            raise ApiException(status=500, reason="Internal")
        if plural == "exporters":
            return {"items": [{"metadata": {"name": "e1", "uid": "uid-e1", "labels": {"run": "r1"}}}]}
        return {"items": []}

    api.list_namespaced_custom_object.side_effect = list_objects
    assert await _kube(api).delete_matching("run=r1") == ["list leases for the exporter dependency check: Internal"]
    api.delete_namespaced_custom_object.assert_not_awaited()


@pytest.mark.anyio
async def test_an_accepted_delete_is_confirmed_gone_for_clients_and_exporters():
    # An accepted delete is not a deletion: a finalizer can retain a client or exporter — and
    # with them their credential Secrets — under the same UID, so the sweep reports them and a
    # later one completes once the finalizer lets go.
    api = AsyncMock()
    objects = {
        ("clients", "c1"): {"metadata": {"name": "c1", "uid": "uid-c1", "labels": {"run": "r1"}}},
        ("exporters", "e1"): {"metadata": {"name": "e1", "uid": "uid-e1", "labels": {"run": "r1"}}},
    }
    finalizer = True  # retains objects after an accepted delete

    async def list_objects(group, version, namespace, plural, *, label_selector, _request_timeout):
        return {"items": [obj for (p, _), obj in objects.items() if p == plural]}

    async def get_object(group, version, namespace, plural, name, _request_timeout):
        if (plural, name) not in objects:
            raise ApiException(status=404)
        return objects[(plural, name)]

    async def delete_object(group, version, namespace, plural, name, _request_timeout, body=None):
        if finalizer:
            return  # the delete is accepted, but the finalizer retains the object
        objects.pop((plural, name), None)

    api.list_namespaced_custom_object.side_effect = list_objects
    api.get_namespaced_custom_object.side_effect = get_object
    api.delete_namespaced_custom_object.side_effect = delete_object
    kube = _kube(api)

    assert await kube.delete_matching("run=r1") == [
        "delete exporters/e1: ValueError: still present after the delete was accepted",
        "delete clients/c1: ValueError: still present after the delete was accepted",
    ]
    # The finalizer lets go: the next sweep confirms disappearance by identity and completes.
    finalizer = False
    assert await kube.delete_matching("run=r1") == []
    assert not objects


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

    monkeypatch.setattr(cluster, "_ClientsServiceAccountApi", type("Clients", (FakeApi,), {}))
    monkeypatch.setattr(cluster, "_ExportersServiceAccountApi", type("Exporters", (FakeApi,), {}))
    async with open_kube(ClusterConfig(context="kind", namespace="perf", kubeconfig="/kc")) as kube:
        assert kube.namespace == "perf"
        assert kube.api == "Clients-api"
        assert (kube.clients, kube.exporters) == tuple(opened)
        assert all(api.args == ("perf", "/kc", "kind") and not api.closed for api in opened)
    assert all(api.closed for api in opened)


@pytest.mark.anyio
async def test_in_cluster_run_loads_the_pod_service_account(monkeypatch):
    """In a pod with no kubeconfig or context, load the pod's service account."""
    # Through the real __aenter__ entrypoint; the loaders are patched, and the
    # client is never used, so nothing touches the API or the network.
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    for api_cls in (cluster._ClientsServiceAccountApi, cluster._ExportersServiceAccountApi):
        with (
            patch("kubernetes_asyncio.config.load_incluster_config") as incluster,
            patch("kubernetes_asyncio.config.load_kube_config") as kubeconfig,
        ):
            async with api_cls("perf"):
                pass
        incluster.assert_called_once_with()
        kubeconfig.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(("config_file", "context"), [("kubeconfig", "production"), (None, "production")])
async def test_in_cluster_run_honors_an_explicit_target(monkeypatch, config_file, context):
    """A named kubeconfig or context is honored even inside a pod."""
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
    with (
        patch("kubernetes_asyncio.config.load_incluster_config") as incluster,
        patch("kubernetes_asyncio.config.load_kube_config", new=AsyncMock()) as kubeconfig,
    ):
        async with cluster._ClientsServiceAccountApi("perf", config_file, context):
            pass
    incluster.assert_not_called()
    kubeconfig.assert_awaited_once_with(config_file, context)


@pytest.mark.anyio
async def test_outside_a_pod_nothing_named_fails_closed(monkeypatch):
    """Outside a pod there is no implicit target, not even the kubeconfig's current context."""
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)
    with (
        patch("kubernetes_asyncio.config.load_incluster_config") as incluster,
        patch("kubernetes_asyncio.config.load_kube_config", new=AsyncMock()) as kubeconfig,
        pytest.raises(RuntimeError, match="no kubeconfig or context"),
    ):
        async with cluster._ClientsServiceAccountApi("perf"):
            pass
    incluster.assert_not_called()
    kubeconfig.assert_not_called()


def test_ledger_appends_entries(tmp_path):
    ledger = Ledger(tmp_path / "owned.jsonl")
    assert ledger.entries() == []
    ledger.add({"kind": "workdir", "path": "/tmp/x"})
    ledger.add({"kind": "process", "pid": 1, "marker": "m"})
    assert Ledger(ledger.path).entries() == [
        {"kind": "workdir", "path": "/tmp/x"},
        {"kind": "process", "pid": 1, "marker": "m"},
    ]


def test_ledger_keeps_complete_records_around_damaged_lines(tmp_path):
    ledger = Ledger(tmp_path / "owned.jsonl")
    ledger.add({"kind": "workdir", "path": "/tmp/x"})
    with ledger.path.open("a") as f:
        # A torn write mid-journal, then a non-object line; a complete record follows them.
        f.write('{"kind": "process", "uid": \n[1, 2]\n')
    with ledger.path.open("ab") as f:
        f.write(b"\xff\xfe garbage\n")  # undecodable bytes: add() only ever writes ASCII JSON
    ledger.add({"kind": "process", "argv": []})
    entries = ledger.entries()
    # Every complete record is kept — before and after the damage — and the damaged lines are
    # counted, never kept and never quoted.
    assert entries == [{"kind": "workdir", "path": "/tmp/x"}, {"kind": "process", "argv": []}]
    assert ledger.damaged == 3
    # The count is recomputed on every read, and a missing ledger reads as undamaged.
    assert ledger.entries() == entries
    assert ledger.damaged == 3
    ledger.path.unlink()
    assert ledger.entries() == [] and ledger.damaged == 0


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


def test_intent_drops_only_the_configured_variable_from_the_child_env(tmp_path, monkeypatch):
    monkeypatch.setattr(cluster, "_proc_identity", lambda: "test-namespace")
    monkeypatch.setenv("OVD_TEST_BEARER", "secret-token")
    monkeypatch.setenv("OVD_TEST_KEPT", "kept")
    ledger = Ledger(tmp_path / "owned.jsonl")
    entry, env = ledger.process_intent(["python", "-m", "example"], drop_env="OVD_TEST_BEARER")
    # The provenance nonce stays, only the configured variable is excluded.
    assert cluster._NONCE_ENV in env and env["OVD_TEST_KEPT"] == "kept"
    assert "OVD_TEST_BEARER" not in env
    # The token value never reaches the ledger: only argv and the nonce digest are recorded.
    assert "secret-token" not in ledger.path.read_text()
    # Unconfigured, the child environment is the parent's unchanged.
    assert ledger.process_intent(entry["argv"])[1]["OVD_TEST_BEARER"] == "secret-token"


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


@pytest.mark.anyio
async def test_owned_uid_with_a_client_checks_the_clientref_on_the_same_snapshot():
    api = AsyncMock()
    lease = {
        "metadata": {"name": "l1", "uid": "uid-1", "labels": {"pool": "mine"}},
        "spec": {"clientRef": {"name": "c-other"}},
    }
    api.get_namespaced_custom_object.return_value = lease
    kube = _kube(api)
    # A lease carrying this pool's labels but held by another client is foreign: labels alone
    # are not ownership, because the controller copies a lease request's labels onto the lease.
    with pytest.raises(cluster.NotOwnedError, match="not held by client c-mine"):
        await kube.owned_uid("leases", "l1", {"pool": "mine"}, client="c-mine")
    # Labels, client and UID are read from one snapshot: one get whatever the verdict.
    api.get_namespaced_custom_object.assert_awaited_once_with(
        *_custom("leases"), "l1", _request_timeout=REQUEST_TIMEOUT
    )
    lease["spec"]["clientRef"]["name"] = "c-mine"
    assert await kube.owned_uid("leases", "l1", {"pool": "mine"}, client="c-mine") == "uid-1"
    # Without a client to bind, only the labels decide.
    assert await kube.owned_uid("leases", "l1", {"pool": "mine"}) == "uid-1"


@pytest.mark.anyio
async def test_uid_of_reads_identity_without_checking_ownership():
    api = AsyncMock()
    kube = _kube(api)
    # Labels are ignored: this verifies absence by identity, not ownership.
    api.get_namespaced_custom_object.return_value = {"metadata": {"labels": {"pool": "another"}, "uid": "uid-1"}}
    assert await kube.uid_of("clients", "c1") == "uid-1"
    api.get_namespaced_custom_object.side_effect = ApiException(status=404)
    assert await kube.uid_of("clients", "c1") is None
    api.get_namespaced_custom_object.side_effect = ApiException(status=403)
    with pytest.raises(ApiException):
        await kube.uid_of("clients", "c1")
    api.get_namespaced_custom_object.side_effect = None
    api.get_namespaced_custom_object.return_value = {"metadata": {"uid": None}}
    # An unreadable object must not read as absence, which would release the name.
    with pytest.raises(ValueError, match="usable uid"):
        await kube.uid_of("clients", "c1")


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
