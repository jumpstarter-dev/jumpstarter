import os
import signal
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest
from anyio import sleep
from kubernetes_asyncio.client.exceptions import ApiException

from . import cluster
from .cluster import (
    _REQUIRED_PERMISSIONS,
    REQUEST_TIMEOUT,
    Kube,
    Ledger,
    open_kube,
    owns_process,
    signal_tree,
    stop_orphan,
)
from .config import ClusterConfig
from .context_test import SLEEPER, STUBBORN, linux_only


def _kube(api) -> Kube:
    return Kube(SimpleNamespace(api=api), SimpleNamespace(), "perf")  # ty: ignore[invalid-argument-type]


def _custom(plural):
    return ("jumpstarter.dev", "v1alpha1", "perf", plural)


@pytest.mark.anyio
async def test_create_labels_the_object():
    api = AsyncMock()
    await _kube(api).create("exporters", "e1", {"run": "r1"})
    api.create_namespaced_custom_object.assert_awaited_once_with(
        *_custom("exporters"),
        {
            "apiVersion": "jumpstarter.dev/v1alpha1",
            "kind": "Exporter",
            "metadata": {"name": "e1", "labels": {"run": "r1"}},
        },
        _request_timeout=REQUEST_TIMEOUT,
    )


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
        return {"items": [{"metadata": {"name": n}} for n in names[plural]]}

    async def delete_object(group, version, namespace, plural, name, _request_timeout):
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
    assert api.delete_namespaced_custom_object.await_args_list == [
        call(*_custom(plural), name, _request_timeout=REQUEST_TIMEOUT)
        for plural, name in [("exporters", "e1"), ("exporters", "e2"), ("clients", "c1")]
    ]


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
                    quota({"count/leases.jumpstarter.dev": "20"}),
                ]
            )

    monkeypatch.setattr(cluster, "CoreV1Api", FakeCore)
    assert await _kube(SimpleNamespace(api_client="client")).quota_headroom() == {
        "count/secrets": 5,
        "pods": 8,
        "count/leases.jumpstarter.dev": 20,
    }


@pytest.mark.anyio
async def test_missing_permissions_reports_denied_reviews(monkeypatch):
    reviews = []
    denied = {("leases", "delete"), ("secrets", "get")}

    class FakeAuthz:
        def __init__(self, api_client):
            assert api_client == "client"

        async def create_self_subject_access_review(self, review):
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


def _spawn(script, marker, **kwargs) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", script, marker], **kwargs)


def _wait_until(condition):
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.01)


@linux_only
def test_signal_tree_reaches_the_forked_child(tmp_path):
    marker = str(tmp_path / "exporter.yaml")
    # Like `jmp run`, the parent forks a child that leads its own process group.
    parent_script = (
        "import subprocess, sys, time\n"
        f"command = [sys.executable, '-c', {SLEEPER!r}, sys.argv[1] + '-child']\n"
        "child = subprocess.Popen(command, start_new_session=True)\n"
        "print(child.pid, flush=True)\n"
        "time.sleep(30)\n"
    )
    parent = _spawn(parent_script, marker, stdout=subprocess.PIPE, text=True)
    assert parent.stdout is not None
    child = int(parent.stdout.readline())
    try:
        _wait_until(lambda: owns_process(child, marker + "-child"))
        signal_tree(parent.pid, signal.SIGTERM)
        assert parent.wait(5) == -signal.SIGTERM
        _wait_until(lambda: not owns_process(child, marker + "-child"))
    finally:
        parent.kill()
        parent.stdout.close()
        if owns_process(child, marker + "-child"):
            os.kill(child, signal.SIGKILL)


@pytest.fixture
def _fast_sleep(monkeypatch):
    monkeypatch.setattr(cluster, "sleep", lambda seconds: sleep(0.01))


@pytest.mark.anyio
async def test_stop_orphan_ignores_processes_it_does_not_own(monkeypatch):
    signaled = []
    monkeypatch.setattr(cluster, "signal_tree", lambda pid, sig: signaled.append(pid))
    assert await stop_orphan(2**22 + 12345, "anything")
    assert signaled == []


@linux_only
@pytest.mark.anyio
@pytest.mark.usefixtures("_fast_sleep")
async def test_stop_orphan_terminates(tmp_path):
    process = _spawn(SLEEPER, str(tmp_path / "e.yaml"))
    try:
        _wait_until(lambda: owns_process(process.pid, str(tmp_path / "e.yaml")))
        assert await stop_orphan(process.pid, str(tmp_path / "e.yaml"))
        assert process.wait(5) == -signal.SIGTERM
    finally:
        process.kill()


@linux_only
@pytest.mark.anyio
@pytest.mark.usefixtures("_fast_sleep")
async def test_stop_orphan_kills_after_grace(tmp_path):
    process = _spawn(STUBBORN, str(tmp_path / "e.yaml"), stdout=subprocess.PIPE, text=True)
    try:
        assert process.stdout is not None and process.stdout.readline() == "ready\n"
        assert await stop_orphan(process.pid, str(tmp_path / "e.yaml"), grace=0.05)
        assert process.wait(5) == -signal.SIGKILL
    finally:
        process.kill()
        process.stdout.close()


@linux_only
@pytest.mark.anyio
@pytest.mark.usefixtures("_fast_sleep")
async def test_stop_orphan_reports_a_survivor(tmp_path, monkeypatch):
    monkeypatch.setattr(cluster, "signal_tree", lambda pid, sig: None)
    process = _spawn(SLEEPER, str(tmp_path / "e.yaml"))
    try:
        _wait_until(lambda: owns_process(process.pid, str(tmp_path / "e.yaml")))
        assert not await stop_orphan(process.pid, str(tmp_path / "e.yaml"), grace=0)
    finally:
        process.kill()
        process.wait()
