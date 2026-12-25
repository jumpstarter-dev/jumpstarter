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
from jumpstarter_kubernetes.util import AbstractAsyncCustomObjectApi
from kubernetes_asyncio import config as kube_config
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


def _client_ref(lease: dict[str, Any]) -> str | None:
    """The client name a lease's ``spec.clientRef`` records, when it is usable."""
    spec = lease.get("spec")
    ref = spec.get("clientRef") if isinstance(spec, dict) else None
    name = ref.get("name") if isinstance(ref, dict) else None
    return name if isinstance(name, str) and name else None


def _protect_owner(lease: dict[str, Any], keep_clients: set[str] | None) -> set[str] | None:
    """Keep a failing lease's client out of the clients pass: it is the retry evidence.

    A lease without a usable clientRef returns ``None``, which keeps every selected client.
    """
    if keep_clients is not None and (client_name := _client_ref(lease)):
        keep_clients.add(client_name)
        return keep_clients
    return None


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

    async def owned_uid(
        self, plural: str, name: str, labels: dict[str, str], *, client: str | None = None
    ) -> str | None:
        """The object's UID when one snapshot proves it ours: the labels, and for a lease the
        requesting ``client``, never a mix of reads.
        """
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
        if client is not None and _client_ref(obj) != client:
            # The controller binds a lease to the client that requested it, so a lease held by
            # another client is foreign even when it carries this pool's labels.
            raise NotOwnedError(f"{plural}/{name} is not held by client {client}")
        uid = meta.get("uid")
        if not isinstance(uid, str) or not uid:
            # A malformed response must not pass as ownership: without a usable uid a delete could
            # not be preconditioned, so this fails closed like any other unreadable object.
            raise ValueError(f"{plural}/{name} has no usable uid")
        return uid

    async def uid_of(self, plural: str, name: str) -> str | None:
        """The object's current UID, or None when it no longer exists.

        No ownership is implied: callers that know the object they created use this to verify
        absence by identity, so a label flip on a still-existing object cannot read as deletion.
        """
        try:
            obj = await self.api.get_namespaced_custom_object(
                _GROUP, _VERSION, self.namespace, plural, name, _request_timeout=REQUEST_TIMEOUT
            )
        except ApiException as e:
            if e.status == 404:
                return None
            raise
        uid = obj["metadata"].get("uid")
        if not isinstance(uid, str) or not uid:
            # An unreadable object must not read as absence, which would release the name.
            raise ValueError(f"{plural}/{name} has no usable uid")
        return uid

    async def _gone(self, plural: str, name: str, uid: str) -> bool:
        """Whether a delete the API accepted actually removed the listed object.

        Kubernetes can accept a delete while finalizers retain the object, so disappearance is
        confirmed by identity: 404 or a different UID means gone; the same UID, or a read that
        fails, means the object may still be there.
        """
        try:
            return await self.uid_of(plural, name) != uid
        except Exception:  # noqa: BLE001 - an unreadable object cannot confirm absence
            return False

    async def list_names(self, plural: str, label_selector: str) -> list[str]:
        return [item["metadata"]["name"] for item in await self._list_labeled(plural, label_selector)]

    async def _list_labeled(self, plural: str, label_selector: str) -> list[dict[str, Any]]:
        result = await self.api.list_namespaced_custom_object(
            _GROUP, _VERSION, self.namespace, plural, label_selector=label_selector, _request_timeout=REQUEST_TIMEOUT
        )
        items = result.get("items") if isinstance(result, dict) else None
        if not isinstance(items, list):
            # A malformed listing cannot prove the objects absent: report it like a failed
            # listing instead of treating the missing items as an empty set.
            raise ValueError(f"malformed {plural} listing response")  # noqa: TRY004 - a malformed response, not a type error
        return items

    async def _delete_listed(self, plural: str, item: dict[str, Any], label_selector: str) -> None:
        """Delete one listed object under its snapshot's UID precondition, or raise for the sweep to report.

        A lease that is not this sweep's returns quietly; an accepted delete is confirmed to
        have removed the listed object.
        """
        meta = item.get("metadata") or {}
        name = meta.get("name")
        uid = meta.get("uid")
        if not isinstance(name, str) or not name or not isinstance(uid, str) or not uid:
            # Without a usable identity the delete could not be preconditioned.
            raise ValueError("no usable name or uid")
        if plural == "leases" and not await self._lease_owned(item, label_selector):
            return
        await self.delete(plural, name, uid=uid)
        if not await self._gone(plural, name, uid):
            # An accepted delete is not a deletion: a finalizer can retain the same UID. The
            # reported failure lets a later sweep retry once the finalizer lets go; a retained
            # lease also keeps its client as retry evidence.
            raise ValueError("still present after the delete was accepted")

    async def delete_matching(self, label_selector: str) -> list[str]:  # noqa: C901 - a fail-closed sweep over three plurals
        """Delete leases, exporters and clients carrying the labels. Returns failure messages; never raises.

        Every delete is preconditioned with the UID of the exact listed object, so a replacement
        that appears at a name after the listing is never removed. Leases additionally need the
        requesting client that ``spec.clientRef`` records to carry the labels: the controller
        copies a lease request's labels onto the Lease, so labels alone are not ownership for them.
        A client that an unresolved lease names is kept, not deleted: it is the evidence a later
        sweep needs to attribute and retry that lease. An exporter that a lease in the namespace
        still references — by owner-reference UID, or by the exporter name its status assigns or
        its spec pins — is kept and reported: deleting it would cascade to the lease, which may
        be foreign and outside the run's label selection.
        """
        failures = []
        # ``keep_clients is None`` keeps every selected client: the leases could not be listed,
        # or a failing one has no usable clientRef, so any of the clients may be its owner.
        keep_clients: set[str] | None = set()
        for plural in ("leases", "exporters", "clients"):
            try:
                items = await self._list_labeled(plural, label_selector)
            except Exception as e:  # noqa: BLE001 - reported to the caller, which is cleaning up
                failures.append(f"list {plural}: {_reason(e)}")
                if plural == "leases":
                    keep_clients = None
                continue
            # Exporter dependency evidence from every lease in the namespace, gathered after the
            # leases pass: UIDs from owner references and names from status/spec exporterRefs,
            # because the reconciler persists the assignment before the owner reference. A
            # referenced exporter cascades its deletion to its leases. ``None`` means the
            # dependency could not be verified, which keeps every exporter; a listing that
            # cannot be trusted proves nothing either way.
            dependents: tuple[set[str], set[str]] | None = None
            if plural == "exporters" and items:
                try:
                    dependents = await self._lease_dependent_exporters()
                except Exception as e:  # noqa: BLE001 - an unverifiable dependency fails closed
                    failures.append(f"list leases for the exporter dependency check: {_reason(e)}")
            for item in items:
                meta = item.get("metadata") or {}
                name = meta.get("name")
                label = f"{plural}/{name}" if isinstance(name, str) and name else f"listed {plural} object"
                if plural == "clients" and (keep_clients is None or (isinstance(name, str) and name in keep_clients)):
                    continue
                if plural == "exporters":
                    if dependents is None:
                        continue  # already reported above: no dependency could be verified
                    referenced_uids, referenced_names = dependents
                    if (isinstance(meta.get("uid"), str) and meta["uid"] in referenced_uids) or (
                        isinstance(name, str) and name in referenced_names
                    ):
                        failures.append(f"keep {label}: a lease still references it")
                        continue
                try:
                    await self._delete_listed(plural, item, label_selector)
                except Exception as e:  # noqa: BLE001 - reported to the caller, which is cleaning up
                    failures.append(f"delete {label}: {_reason(e)}")
                    if plural == "leases":
                        keep_clients = _protect_owner(item, keep_clients)
        return failures

    async def _lease_dependent_exporters(self) -> tuple[set[str], set[str]]:
        """(UIDs, names) of exporters that any lease in the namespace still depends on.

        The lease reconciler persists the assigned exporter in ``status.exporterRef`` first and
        its owner reference in a separate update, so both kinds of evidence count: an owner
        reference by UID, and an exporterRef name — assigned in ``status``, or pinned in
        ``spec``, which the scheduler binds to exactly that exporter. A dependent lease can sit
        outside this run's label selection, so every lease in the namespace is listed, not just
        the sweep's own. A lease whose dependency fields cannot be read raises: an unverifiable
        dependency must not read as no dependency.
        """
        uids: set[str] = set()
        names: set[str] = set()
        for lease in await self._list_labeled("leases", ""):
            uids |= self._owner_ref_uids(lease)
            for where in ("spec", "status"):
                if name := self._exporter_ref_name(lease, where):
                    names.add(name)
        return uids, names

    @staticmethod
    def _owner_ref_uids(lease: dict[str, Any]) -> set[str]:
        """The owner-reference UIDs a lease carries; a reference that cannot be read raises."""
        meta = lease.get("metadata")
        if not isinstance(meta, dict):
            raise ValueError("malformed lease metadata in the dependency listing")  # noqa: TRY004 - a malformed response, not a type error
        refs = meta.get("ownerReferences") or []
        if not isinstance(refs, list):
            raise ValueError("malformed ownerReferences in the dependency listing")  # noqa: TRY004 - a malformed response, not a type error
        uids = set()
        for ref in refs:
            uid = ref.get("uid") if isinstance(ref, dict) else None
            if not isinstance(uid, str) or not uid:
                raise ValueError("owner reference without a usable uid in the dependency listing")
            uids.add(uid)
        return uids

    @staticmethod
    def _exporter_ref_name(lease: dict[str, Any], where: str) -> str | None:
        """The exporter name a lease's ``spec`` pins or ``status`` assigns, when usable."""
        section = lease.get(where)
        if section is None:
            return None
        if not isinstance(section, dict):
            raise ValueError(f"malformed lease {where} in the dependency listing")  # noqa: TRY004 - a malformed response, not a type error
        ref = section.get("exporterRef")
        if ref is None:
            return None
        if not isinstance(ref, dict) or not isinstance(ref.get("name"), str) or not ref["name"]:
            raise ValueError(f"malformed {where}.exporterRef in the dependency listing")
        return ref["name"]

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
        client_name = _client_ref(lease)
        if client_name is None:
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


class _InClusterServiceAccount:
    """Load the pod's service account when no kubeconfig or context is named.

    The shared loader always reads a kubeconfig (its default is the file's
    current context), which does not exist inside a pod. Until
    jumpstarter-kubernetes grows that branch itself, this is the package-local
    seam: it leans on the protected ``_load_kube_config`` override point.
    Only ever mixed into ``AbstractAsyncCustomObjectApi`` subclasses.
    """

    async def _load_kube_config(self: AbstractAsyncCustomObjectApi) -> None:
        if self.config_file is None and self.context is None:
            if os.environ.get("KUBERNETES_SERVICE_HOST"):
                # load_incluster_config is sync (it reads the token file and CA).
                kube_config.load_incluster_config()
                return
            # Outside a pod there is no implicit target; loading the
            # kubeconfig's current context behind overdrive's back is never allowed.
            raise RuntimeError("no kubeconfig or context named outside a Kubernetes pod; set context in the run config")
        await AbstractAsyncCustomObjectApi._load_kube_config(self)


class _ClientsServiceAccountApi(_InClusterServiceAccount, ClientsV1Alpha1Api):
    pass


class _ExportersServiceAccountApi(_InClusterServiceAccount, ExportersV1Alpha1Api):
    pass


@asynccontextmanager
async def open_kube(cluster: ClusterConfig):
    async with (
        _ClientsServiceAccountApi(cluster.namespace, cluster.kubeconfig, cluster.context) as clients,
        _ExportersServiceAccountApi(cluster.namespace, cluster.kubeconfig, cluster.context) as exporters,
    ):
        yield Kube(clients, exporters, cluster.namespace)


class Ledger:
    """Persistent record of local things a crashed run leaves behind: processes and its private directory.

    Cluster objects need no entry: they carry the run label, which ``cleanup`` selects on.
    """

    def __init__(self, path: Path):
        self.path = path
        self.damaged = 0  # lines the last entries() call could not parse; read after calling entries()

    def add(self, entry: dict[str, Any]) -> None:
        with self.path.open("a") as f:
            f.write(json.dumps(entry) + "\n")

    def entries(self) -> list[dict[str, Any]]:
        """Every complete record, keeping those around damaged lines; ``self.damaged`` counts the rest.

        A torn write must not discard the complete records before or after it, so each line is
        decoded and parsed on its own (``add`` emits ASCII JSON, so any byte that will not
        decode is damage). A line that cannot be decoded or parsed, or that parses to a
        non-object, is counted — never kept and never quoted, its content is untrusted — and
        the caller reports the count and keeps the recovery files until the damage is resolved
        by hand.
        """
        if not self.path.exists():
            self.damaged = 0
            return []
        entries = []
        self.damaged = 0
        for line in self.path.read_bytes().split(b"\n"):
            if not line:
                continue
            try:
                entry = json.loads(line.decode())
            except ValueError:  # UnicodeDecodeError is a ValueError: undecodable bytes are damage
                self.damaged += 1
                continue
            if isinstance(entry, dict):
                entries.append(entry)
            else:
                self.damaged += 1
        return entries

    def process_intent(self, argv: list[str], drop_env: str | None = None) -> tuple[dict[str, Any], dict[str, str]]:
        """Record the spawn and build its environment; ``drop_env`` names one variable to exclude.

        The monitoring bearer is the only Overdrive secret in the runner's environment, and no
        child needs it, so the configured token variable is removed from the child environment
        while the launch nonce — the orphan-matching provenance marker — stays.
        """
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
        env = {**os.environ, _NONCE_ENV: nonce}
        if drop_env is not None:
            env.pop(drop_env, None)
        return entry, env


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
