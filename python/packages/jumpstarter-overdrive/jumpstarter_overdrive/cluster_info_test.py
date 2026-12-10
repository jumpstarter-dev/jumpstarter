from types import SimpleNamespace as NS

import pytest
from kubernetes_asyncio.client.exceptions import ApiException

from . import cluster_info
from .cluster import Kube
from .cluster_info import collect, describe, parse_quantity


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("4", 4),
        ("1500m", 1.5),
        ("0.5", 0.5),
        ("1Gi", 2**30),
        ("16374468Ki", 16374468 * 1024),
        ("2M", 2e6),
        ("1Pi", 2**50),
        ("2Ei", 2**61),
        ("1P", 1e15),
        ("1E", 1e18),
        ("-2.5E+3", -2500),
        ("+5e-2", 0.05),
        ("1u", 1e-6),
        ("1n", 1e-9),
    ],
)
def test_parse_quantity(value, expected):
    assert parse_quantity(value) == expected


def _container(name, image, requests=None, limits=None):
    return NS(name=name, image=image, resources=NS(requests=requests, limits=limits))


def _deployment(name, containers, replicas=1, ready=1):
    return NS(
        metadata=NS(name=name),
        spec=NS(replicas=replicas, template=NS(spec=NS(containers=containers))),
        status=NS(ready_replicas=ready),
    )


DEPLOYMENTS = {
    "component=controller": [
        _deployment(
            "jumpstarter-controller",
            [_container("manager", "quay.io/js/controller:0.9.0", {"cpu": "200m"}, {"cpu": "1", "memory": "1Gi"})],
        )
    ],
    "component=router": [
        _deployment("jumpstarter-router-0", [_container("router", "quay.io/js/controller:0.9.0")], 1, 0)
    ],
}
PODS = {
    "component=controller": [NS(status=NS(container_statuses=[NS(image_id="quay.io/js/controller@sha256:aa")]))],
    "component=router": [NS(status=NS(container_statuses=None))],
}


COMPONENTS = {"controller": ("lab", "component=controller"), "router": ("lab", "component=router")}


@pytest.fixture
def apis(monkeypatch):
    """Fake API classes answering from the tables above; `denied` names the calls that get 403."""
    denied: set[str] = set()
    empty: set[str] = set()
    calls: list[tuple[str, str, str]] = []

    def check(call):
        if call in denied:
            raise ApiException(status=403, reason="Forbidden")

    class Version:
        def __init__(self, api_client):
            pass

        async def get_code(self, *, _request_timeout):
            assert _request_timeout == cluster_info.REQUEST_TIMEOUT
            check("version")
            return NS(git_version="v1.34.2", platform="linux/amd64")

    class Core:
        def __init__(self, api_client):
            pass

        async def list_node(self, *, _request_timeout):
            assert _request_timeout == cluster_info.REQUEST_TIMEOUT
            check("nodes")
            node = NS(status=NS(allocatable={"cpu": "5500m", "memory": "16374468Ki"}))
            return NS(items=[node, NS(status=NS(allocatable=None))])

        async def list_namespaced_pod(self, namespace, label_selector, *, _request_timeout):
            assert _request_timeout == cluster_info.REQUEST_TIMEOUT
            calls.append(("pods", namespace, label_selector))
            return NS(items=PODS[label_selector])

    class Apps:
        def __init__(self, api_client):
            pass

        async def list_namespaced_deployment(self, namespace, label_selector, *, _request_timeout):
            assert _request_timeout == cluster_info.REQUEST_TIMEOUT
            calls.append(("deployments", namespace, label_selector))
            check("deployments")
            return NS(items=[] if label_selector in empty else DEPLOYMENTS[label_selector])

    monkeypatch.setattr(cluster_info, "VersionApi", Version)
    monkeypatch.setattr(cluster_info, "CoreV1Api", Core)
    monkeypatch.setattr(cluster_info, "AppsV1Api", Apps)
    return NS(denied=denied, empty=empty, calls=calls)


@pytest.mark.anyio
async def test_collect_records_versions_capacity_and_components(apis):
    info = await collect(None, COMPONENTS)  # ty: ignore[invalid-argument-type]
    assert info["kubernetes"] == {"version": "v1.34.2", "platform": "linux/amd64"}
    assert info["nodes"] == {
        "count": 2,
        "allocatable_cpu_cores": 5.5,
        "allocatable_memory_bytes": 16374468 * 1024,
    }
    assert info["controller"] == {
        "deployments": [
            {
                "name": "jumpstarter-controller",
                "replicas": 1,
                "ready_replicas": 1,
                "containers": [
                    {
                        "name": "manager",
                        "image": "quay.io/js/controller:0.9.0",
                        "requests": {"cpu": "200m"},
                        "limits": {"cpu": "1", "memory": "1Gi"},
                    }
                ],
            }
        ],
        "image_ids": ["quay.io/js/controller@sha256:aa"],
    }
    assert info["router"]["deployments"][0]["containers"][0]["limits"] == {}
    assert info["router"]["image_ids"] == []
    assert describe(info) == (
        "Kubernetes v1.34.2; 2 node(s), 5.5 CPU, 15.6 GiB; "
        "controller 1/1 x quay.io/js/controller:0.9.0 (cpu 1, memory 1Gi); "
        "router 0/1 x quay.io/js/controller:0.9.0 (no limits)"
    )


@pytest.mark.anyio
async def test_kube_collects_through_its_api_client_and_namespace(monkeypatch):
    api_client = object()
    calls = []

    async def fake_collect(client, components):
        calls.append((client, components))
        return {"kubernetes": {}}

    monkeypatch.setattr(cluster_info, "collect", fake_collect)
    kube = Kube(NS(api=NS(api_client=api_client)), NS(), "lab")  # ty: ignore[invalid-argument-type]
    assert await kube.cluster_info(COMPONENTS) == {"kubernetes": {}}
    assert calls == [(api_client, COMPONENTS)]


@pytest.mark.anyio
async def test_unreadable_sections_say_why_instead_of_failing(apis):
    apis.denied.update({"version", "nodes"})
    apis.empty.add("component=router")
    info = await collect(None, COMPONENTS)  # ty: ignore[invalid-argument-type]
    assert info["kubernetes"] == {"unavailable": "403 Forbidden"}
    assert info["nodes"] == {"unavailable": "403 Forbidden"}
    assert info["router"] == {"unavailable": "no deployment labeled component=router in lab"}
    assert describe(info) == (
        "controller 1/1 x quay.io/js/controller:0.9.0 (cpu 1, memory 1Gi); unreadable: kubernetes, nodes, router"
    )


@pytest.mark.anyio
async def test_components_are_looked_up_where_they_are_configured(apis, monkeypatch):
    monkeypatch.setitem(PODS, "app=ctrl", PODS["component=controller"])
    monkeypatch.setitem(DEPLOYMENTS, "app=ctrl", DEPLOYMENTS["component=controller"])
    info = await collect(None, {"controller": ("system", "app=ctrl")})  # ty: ignore[invalid-argument-type]
    assert info["controller"]["deployments"][0]["name"] == "jumpstarter-controller"
    assert ("deployments", "system", "app=ctrl") in apis.calls
    assert ("pods", "system", "app=ctrl") in apis.calls
    assert "router" not in info
