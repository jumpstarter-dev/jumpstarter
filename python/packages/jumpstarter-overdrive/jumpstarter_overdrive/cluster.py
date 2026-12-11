import json
import logging
import os
import signal
import time
from collections.abc import Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

from anyio import sleep
from jumpstarter_kubernetes import ClientsV1Alpha1Api, ExportersV1Alpha1Api
from kubernetes_asyncio.client import (
    AuthorizationV1Api,
    CoreV1Api,
    V1ResourceAttributes,
    V1SelfSubjectAccessReview,
    V1SelfSubjectAccessReviewSpec,
)
from kubernetes_asyncio.client.exceptions import ApiException

from . import cluster_info
from .config import ClusterConfig

logger = logging.getLogger(__name__)

RUN_LABEL = "overdrive.jumpstarter.dev/run-id"
POOL_LABEL = "overdrive.jumpstarter.dev/pool"

# Client-side deadline of every Kubernetes REST call, so a hung API server can't stall the run or its cleanup.
REQUEST_TIMEOUT = 30

_GROUP = "jumpstarter.dev"
_VERSION = "v1alpha1"
_REQUIRED_PERMISSIONS = [
    *(
        (_GROUP, plural, verb)
        for plural in ("clients", "exporters")
        for verb in ("create", "get", "list", "watch", "delete")
    ),
    *((_GROUP, "leases", verb) for verb in ("get", "list", "watch", "delete")),
    (_GROUP, "exporteraccesspolicies", "list"),
    ("", "secrets", "get"),
    ("", "configmaps", "get"),
]


class Kube:
    """The Kubernetes calls overdrive makes, limited to one namespace."""

    def __init__(self, clients: ClientsV1Alpha1Api, exporters: ExportersV1Alpha1Api, namespace: str):
        self.clients = clients
        self.exporters = exporters
        self.api = clients.api
        self.namespace = namespace

    async def create(self, plural: str, name: str, labels: dict[str, str]) -> None:
        kind = {"clients": "Client", "exporters": "Exporter"}[plural]
        await self.api.create_namespaced_custom_object(
            _GROUP,
            _VERSION,
            self.namespace,
            plural,
            {"apiVersion": f"{_GROUP}/{_VERSION}", "kind": kind, "metadata": {"name": name, "labels": labels}},
            _request_timeout=REQUEST_TIMEOUT,
        )

    async def delete(self, plural: str, name: str) -> None:
        try:
            await self.api.delete_namespaced_custom_object(
                _GROUP, _VERSION, self.namespace, plural, name, _request_timeout=REQUEST_TIMEOUT
            )
        except ApiException as e:
            if e.status != 404:
                raise

    async def list_names(self, plural: str, label_selector: str) -> list[str]:
        result = await self.api.list_namespaced_custom_object(
            _GROUP, _VERSION, self.namespace, plural, label_selector=label_selector, _request_timeout=REQUEST_TIMEOUT
        )
        return [item["metadata"]["name"] for item in result["items"]]

    async def delete_matching(self, label_selector: str) -> list[str]:
        """Delete leases, exporters and clients carrying the labels. Returns failure messages; never raises."""
        failures = []
        for plural in ("leases", "exporters", "clients"):
            try:
                names = await self.list_names(plural, label_selector)
            except Exception as e:  # noqa: BLE001 - reported to the caller, which is cleaning up
                failures.append(f"list {plural}: {_reason(e)}")
                continue
            for name in names:
                try:
                    await self.delete(plural, name)
                except Exception as e:  # noqa: BLE001 - reported to the caller, which is cleaning up
                    failures.append(f"delete {plural}/{name}: {_reason(e)}")
        return failures

    async def quota_headroom(self) -> dict[str, float]:
        """What the namespace's ResourceQuotas still allow (hard minus used) per resource; the tightest quota wins."""
        quotas = await CoreV1Api(self.api.api_client).list_namespaced_resource_quota(
            self.namespace, _request_timeout=REQUEST_TIMEOUT
        )
        headroom: dict[str, float] = {}
        for quota in quotas.items:
            used = (quota.status.used if quota.status else None) or {}
            for resource, hard in (quota.spec.hard or {}).items():
                left = cluster_info.parse_quantity(hard) - cluster_info.parse_quantity(used.get(resource, "0"))
                headroom[resource] = min(left, headroom.get(resource, left))
        return headroom

    async def cluster_info(self, components: Mapping[str, tuple[str, str]]) -> dict[str, Any]:
        return await cluster_info.collect(self.api.api_client, components)

    async def access_policies(self) -> list[str]:
        """Exporter access policies in the namespace. With any present, the controller denies our clients."""
        return await self.list_names("exporteraccesspolicies", label_selector="")

    async def missing_permissions(self, extra: Sequence[tuple[str, str, str]] = ()) -> list[str]:
        """Missing permissions in the test namespace, plus ``extra`` core-group (namespace, resource, verb)."""
        authz = AuthorizationV1Api(self.api.api_client)
        missing = []
        checks = [(self.namespace, *p) for p in _REQUIRED_PERMISSIONS] + [(ns, "", r, v) for ns, r, v in extra]
        for namespace, group, resource, verb in checks:
            name, _, subresource = resource.partition("/")
            review = await authz.create_self_subject_access_review(
                V1SelfSubjectAccessReview(
                    spec=V1SelfSubjectAccessReviewSpec(
                        resource_attributes=V1ResourceAttributes(
                            namespace=namespace, group=group, resource=name, subresource=subresource or None, verb=verb
                        )
                    )
                )
            )
            if not review.status.allowed:
                where = f" in namespace {namespace}" if namespace != self.namespace else ""
                missing.append(f"{verb} {resource}{where}")
        return missing


def _reason(error: Exception) -> str:
    return f"{error.reason}" if isinstance(error, ApiException) else f"{type(error).__name__}: {error}"


@asynccontextmanager
async def open_kube(cluster: ClusterConfig):
    async with (
        ClientsV1Alpha1Api(cluster.namespace, cluster.kubeconfig, cluster.context) as clients,
        ExportersV1Alpha1Api(cluster.namespace, cluster.kubeconfig, cluster.context) as exporters,
    ):
        yield Kube(clients, exporters, cluster.namespace)


class Ledger:
    """Persistent record of local things a crashed run leaves behind: processes and its private directory.

    Cluster objects need no entry: they carry the run label, which ``cleanup`` selects on.
    """

    def __init__(self, path: Path):
        self.path = path

    def add(self, entry: dict[str, Any]) -> None:
        with self.path.open("a") as f:
            f.write(json.dumps(entry) + "\n")

    def entries(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        return [json.loads(line) for line in self.path.read_text().splitlines() if line]


# shortcut: process handling reads /proc, so cleanup works on Linux only; use psutil if macOS runners matter.
def owns_process(pid: int, marker: str) -> bool:
    """Whether pid is still the process we started: its command line names our private config file."""
    try:
        return marker.encode() in Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False


def signal_tree(pid: int, sig: int) -> None:
    """Signal a ``jmp run`` process and its forked child, which leads its own process group."""
    with suppress(OSError):
        for child in Path(f"/proc/{pid}/task/{pid}/children").read_text().split():
            with suppress(OSError):
                os.killpg(int(child), sig)
    with suppress(OSError):
        os.kill(pid, sig)


async def stop_orphan(pid: int, marker: str, grace: float = 15) -> bool:
    """Stop a process left by a crashed run. Returns False if it would not die."""
    if not owns_process(pid, marker):
        return True
    signal_tree(pid, signal.SIGTERM)
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        if not owns_process(pid, marker):
            return True
        await sleep(0.5)
    signal_tree(pid, signal.SIGKILL)
    await sleep(0.5)
    return not owns_process(pid, marker)
