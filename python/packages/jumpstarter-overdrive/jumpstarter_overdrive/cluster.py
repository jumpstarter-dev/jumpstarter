import json
import logging
import os
import secrets
import select
import signal
from collections.abc import Mapping, Sequence
from contextlib import ExitStack, asynccontextmanager, contextmanager, suppress
from hashlib import sha256
from pathlib import Path
from typing import Any

from anyio import current_time, sleep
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
from .cluster_info import REQUEST_TIMEOUT
from .config import ClusterConfig

logger = logging.getLogger(__name__)

RUN_LABEL = "overdrive.jumpstarter.dev/run-id"
POOL_LABEL = "overdrive.jumpstarter.dev/pool"


class NotOwnedError(ValueError):
    """The object exists but does not carry this pool's labels: a foreign object, never ours to delete.

    Callers may treat only this error as a definitive foreign object; anything else a read raises,
    such as a malformed API response, means ownership is unknown and must fail closed.
    """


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

    async def create(self, plural: str, name: str, labels: dict[str, str]) -> str:
        kind = {"clients": "Client", "exporters": "Exporter"}[plural]
        obj = await self.api.create_namespaced_custom_object(
            _GROUP,
            _VERSION,
            self.namespace,
            plural,
            {"apiVersion": f"{_GROUP}/{_VERSION}", "kind": kind, "metadata": {"name": name, "labels": labels}},
            _request_timeout=REQUEST_TIMEOUT,
        )
        uid = obj.get("metadata", {}).get("uid")
        if not isinstance(uid, str) or not uid:
            # Without the created object's uid no delete could be UID-preconditioned: fail closed
            # rather than let a malformed create response read as ownership.
            raise ValueError(f"created {plural}/{name} has no usable uid")
        return uid

    async def delete(self, plural: str, name: str, *, uid: str | None = None) -> None:
        precondition = {"body": {"preconditions": {"uid": uid}}} if uid else {}
        try:
            await self.api.delete_namespaced_custom_object(
                _GROUP, _VERSION, self.namespace, plural, name, _request_timeout=REQUEST_TIMEOUT, **precondition
            )
        except ApiException as e:
            if e.status != 404:
                raise

    async def owned_uid(self, plural: str, name: str, labels: dict[str, str]) -> str | None:
        try:
            obj = await self.api.get_namespaced_custom_object(
                _GROUP, _VERSION, self.namespace, plural, name, _request_timeout=REQUEST_TIMEOUT
            )
        except ApiException as e:
            if e.status == 404:
                return None
            raise
        meta = obj["metadata"]
        if not all(meta.get("labels", {}).get(key) == value for key, value in labels.items()):
            raise NotOwnedError(f"{plural}/{name} is not owned by this pool")
        uid = meta.get("uid")
        if not isinstance(uid, str) or not uid:
            # A malformed response must not pass as ownership: without a usable uid a delete could
            # not be preconditioned, so this fails closed like any other unreadable object.
            raise ValueError(f"{plural}/{name} has no usable uid")
        return uid

    async def list_names(self, plural: str, label_selector: str) -> list[str]:
        return [item["metadata"]["name"] for item in await self._list_labeled(plural, label_selector)]

    async def _list_labeled(self, plural: str, label_selector: str) -> list[dict[str, Any]]:
        result = await self.api.list_namespaced_custom_object(
            _GROUP, _VERSION, self.namespace, plural, label_selector=label_selector, _request_timeout=REQUEST_TIMEOUT
        )
        return result.get("items") or []

    async def delete_matching(self, label_selector: str) -> list[str]:
        """Delete leases, exporters and clients carrying the labels. Returns failure messages; never raises.

        Every delete is preconditioned with the UID of the exact listed object, so a replacement
        that appears at a name after the listing is never removed. Leases additionally need the
        requesting client that ``spec.clientRef`` records to carry the labels: the controller
        copies a lease request's labels onto the Lease, so labels alone are not ownership for them.
        """
        failures = []
        for plural in ("leases", "exporters", "clients"):
            try:
                items = await self._list_labeled(plural, label_selector)
            except Exception as e:  # noqa: BLE001 - reported to the caller, which is cleaning up
                failures.append(f"list {plural}: {_reason(e)}")
                continue
            for item in items:
                meta = item.get("metadata") or {}
                name = meta.get("name")
                label = f"{plural}/{name}" if isinstance(name, str) and name else f"listed {plural} object"
                try:
                    uid = meta.get("uid")
                    if not isinstance(name, str) or not name or not isinstance(uid, str) or not uid:
                        # Without a usable identity the delete could not be preconditioned.
                        raise ValueError("no usable name or uid")
                    if plural == "leases" and not await self._lease_owned(item, label_selector):
                        continue
                    await self.delete(plural, name, uid=uid)
                except Exception as e:  # noqa: BLE001 - reported to the caller, which is cleaning up
                    failures.append(f"delete {label}: {_reason(e)}")
        return failures

    async def _lease_owned(self, lease: dict[str, Any], label_selector: str) -> bool:
        """Whether a listed lease snapshot was requested by one of this sweep's clients.

        The snapshot's own labels are rechecked against the sweep, and the client recorded in
        ``spec.clientRef`` must carry them too. An owner that cannot be read as ours raises, so
        the sweep reports the lease instead of deleting it (fail closed); a lease whose snapshot
        lacks the labels is not ours and is skipped.
        """
        wanted = dict(term.split("=", 1) for term in label_selector.split(","))
        labels = lease.get("metadata", {}).get("labels") or {}
        if not all(labels.get(key) == value for key, value in wanted.items()):
            return False
        client_name = lease.get("spec", {}).get("clientRef", {}).get("name")
        if not isinstance(client_name, str) or not client_name:
            raise ValueError("lease has no clientRef name")
        try:
            client = await self.api.get_namespaced_custom_object(
                _GROUP, _VERSION, self.namespace, "clients", client_name, _request_timeout=REQUEST_TIMEOUT
            )
        except ApiException as e:
            if e.status == 404:
                # shortcut: our sweep deletes leases before clients, so a missing client means a
                # foreign or half-swept lease; resolve by hand when this is ever reported.
                raise ValueError(f"client {client_name} of lease not found; ownership unknown") from None
            raise
        client_labels = client.get("metadata", {}).get("labels") or {}
        return all(client_labels.get(key) == value for key, value in wanted.items())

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
                ),
                _request_timeout=REQUEST_TIMEOUT,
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

    def process_intent(self, argv: list[str]) -> tuple[dict[str, Any], dict[str, str]]:
        nonce = secrets.token_hex(32)
        entry = {
            "kind": "process",
            "version": 1,
            "argv": argv,
            "uid": os.geteuid(),
            "nonce_sha256": sha256(nonce.encode()).hexdigest(),
        }
        try:
            entry["proc_identity"] = _proc_identity()
        except OSError:
            # The tracked process can still run; detached recovery will fail closed.
            entry["proc_identity"] = None
        self.add(entry)
        return entry, {**os.environ, _NONCE_ENV: nonce}


_PROC = Path("/proc")
_NONCE_ENV = "JUMPSTARTER_OVERDRIVE_LAUNCH_NONCE"


def _proc_identity() -> str:
    # PID numbers must refer to the same tasks in procfs and pidfd_open.
    if (_PROC / "self").readlink().name != str(os.getpid()):
        raise OSError("procfs uses a different PID namespace")
    mount = (_PROC / "self/mountinfo").read_text().splitlines()
    options = [line.partition(" - ")[2].split() for line in mount if line.split()[4] == str(_PROC)]
    if (
        len(options) != 1
        or options[0][0] != "proc"
        or any(
            option.startswith("hidepid=") and option not in {"hidepid=0", "hidepid=off"}
            for option in options[0][2].split(",")
        )
    ):
        raise OSError("procfs does not provide a complete process view")
    return f"{(_PROC / 'sys/kernel/random/boot_id').read_text().strip()}:{(_PROC / 'self/ns/pid').readlink()}"


def _exited(fd: int) -> bool:
    poll = select.poll()
    poll.register(fd, select.POLLIN)
    return bool(poll.poll(0))


def _matches(path: Path, entry: dict[str, Any], fd: int) -> bool:
    if _exited(fd):
        return False
    try:
        status = (path / "status").read_text().splitlines()
        uid = next((line.split()[2] for line in status if line.startswith("Uid:")), None)
        if uid is None:
            raise OSError("procfs does not report process UID")
        if int(uid) != entry["uid"]:
            return False
        argv = b"\0".join(os.fsencode(arg) for arg in entry["argv"]) + b"\0"
        if (path / "cmdline").read_bytes() != argv:
            return False
        marker = _NONCE_ENV.encode() + b"="
        for value in (path / "environ").read_bytes().split(b"\0"):
            if value.startswith(marker):
                return sha256(value[len(marker) :]).hexdigest() == entry["nonce_sha256"] and not _exited(fd)
        return False
    except OSError:
        if _exited(fd):
            return False
        raise


@contextmanager
def _owned_processes(entry: dict[str, Any]):
    with ExitStack() as stack:
        matches = []
        for path in _PROC.iterdir():
            if not path.name.isdecimal():
                continue
            try:
                fd = os.pidfd_open(int(path.name))
            except ProcessLookupError:
                continue
            try:
                if _matches(path, entry, fd):
                    matches.append((path, fd))
                    stack.callback(os.close, fd)
                    fd = None
            finally:
                if fd is not None:
                    os.close(fd)
        yield matches


async def _signal_owned(entry: dict[str, Any], sig: int, deadline: float) -> bool:
    with _owned_processes(entry) as matches:
        for path, fd in matches:
            if _matches(path, entry, fd):
                with suppress(ProcessLookupError):
                    signal.pidfd_send_signal(fd, sig)
        while current_time() < deadline and any(not _exited(fd) for _, fd in matches):
            await sleep(0.1)
        return bool(matches)


async def stop_orphan(entry: dict[str, Any], grace: float = 15) -> bool:
    """Stop exact launch matches, including forked replacements, without trusting numeric PIDs."""
    try:
        if (
            entry.get("version") != 1
            or entry.get("uid") != os.geteuid()
            or not hasattr(os, "pidfd_open")
            or not hasattr(signal, "pidfd_send_signal")
            or not entry.get("proc_identity")
            or entry["proc_identity"] != _proc_identity()
        ):
            return False
        for sig, timeout in ((signal.SIGTERM, grace), (signal.SIGKILL, 5)):
            deadline = current_time() + timeout
            empty = False
            while True:
                found = await _signal_owned(entry, sig, deadline)
                # Fresh inventory after a supervisor exits: it could have forked during the previous scan.
                if not found and empty:
                    return True
                empty = not found
                if current_time() >= deadline:
                    break
    except (AttributeError, IndexError, KeyError, OSError, StopIteration, TypeError, ValueError):
        # If ownership cannot be checked, leave the recovery evidence in place.
        return False
    return False
