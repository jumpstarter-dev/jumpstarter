"""What a run was measured against: the versions and capacity that identify a cluster or bound its results."""

from collections.abc import Awaitable
from decimal import Decimal
from typing import Any

from kubernetes_asyncio.client import ApiClient, AppsV1Api, CoreV1Api, VersionApi
from kubernetes_asyncio.client.exceptions import ApiException

# The operator's labels on the controller and router deployments and their pods.
COMPONENTS = {"controller": "component=controller", "router": "component=router"}

_SUFFIXES = {
    "m": Decimal("0.001"),
    "k": Decimal(10**3),
    "M": Decimal(10**6),
    "G": Decimal(10**9),
    "T": Decimal(10**12),
    "Ki": Decimal(2**10),
    "Mi": Decimal(2**20),
    "Gi": Decimal(2**30),
    "Ti": Decimal(2**40),
}


def parse_quantity(value: str) -> float:
    """A Kubernetes resource quantity (``1500m``, ``16374468Ki``, ``4``) as a plain number."""
    for suffix in sorted(_SUFFIXES, key=len, reverse=True):
        if value.endswith(suffix):
            return float(Decimal(value[: -len(suffix)]) * _SUFFIXES[suffix])
    return float(Decimal(value))


async def collect(api_client: ApiClient, namespace: str) -> dict[str, Any]:
    """Cluster facts for the run summary. A section the credentials can't read records why instead."""
    info = {"kubernetes": await _readable(_version(api_client)), "nodes": await _readable(_nodes(api_client))}
    for name, selector in COMPONENTS.items():
        info[name] = await _readable(_component(api_client, namespace, selector))
    return info


async def _readable(section: Awaitable[dict[str, Any]]) -> dict[str, Any]:
    try:
        return await section
    except ApiException as e:
        return {"unavailable": f"{e.status} {e.reason}"}


async def _version(api_client: ApiClient) -> dict[str, Any]:
    version = await VersionApi(api_client).get_code()
    return {"version": version.git_version, "platform": version.platform}


async def _nodes(api_client: ApiClient) -> dict[str, Any]:
    nodes = (await CoreV1Api(api_client).list_node()).items
    allocatable = [node.status.allocatable or {} for node in nodes]
    return {
        "count": len(nodes),
        "allocatable_cpu_cores": sum(parse_quantity(a.get("cpu", "0")) for a in allocatable),
        "allocatable_memory_bytes": sum(parse_quantity(a.get("memory", "0")) for a in allocatable),
    }


async def _component(api_client: ApiClient, namespace: str, selector: str) -> dict[str, Any]:
    deployments = (await AppsV1Api(api_client).list_namespaced_deployment(namespace, label_selector=selector)).items
    if not deployments:
        return {"unavailable": f"no deployment labeled {selector} in {namespace}"}
    pods = (await CoreV1Api(api_client).list_namespaced_pod(namespace, label_selector=selector)).items
    return {
        "deployments": [
            {
                "name": d.metadata.name,
                "replicas": d.spec.replicas,
                "ready_replicas": d.status.ready_replicas or 0,
                "containers": [
                    {
                        "name": c.name,
                        "image": c.image,
                        "requests": (c.resources.requests if c.resources else None) or {},
                        "limits": (c.resources.limits if c.resources else None) or {},
                    }
                    for c in d.spec.template.spec.containers
                ],
            }
            for d in deployments
        ],
        # Image tags such as `latest` don't say what ran; the digests the pods report do.
        "image_ids": sorted({s.image_id for p in pods for s in p.status.container_statuses or []}),
    }


def describe(info: dict[str, Any]) -> str:
    """One console line summarizing the cluster facts."""
    parts = []
    if version := info.get("kubernetes", {}).get("version"):
        parts.append(f"Kubernetes {version}")
    nodes = info.get("nodes", {})
    if "count" in nodes:
        memory_gib = nodes["allocatable_memory_bytes"] / 2**30
        parts.append(f"{nodes['count']} node(s), {nodes['allocatable_cpu_cores']:g} CPU, {memory_gib:.1f} GiB")
    for name in COMPONENTS:
        for d in info.get(name, {}).get("deployments", []):
            container = d["containers"][0]
            limits = ", ".join(f"{k} {v}" for k, v in container["limits"].items()) or "no limits"
            parts.append(f"{name} {d['ready_replicas']}/{d['replicas']} x {container['image']} ({limits})")
    unreadable = [name for name, section in info.items() if "unavailable" in section]
    if unreadable:
        parts.append(f"unreadable: {', '.join(unreadable)}")
    return "; ".join(parts)
