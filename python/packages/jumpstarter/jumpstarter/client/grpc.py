from __future__ import annotations

import json
import logging
from collections import OrderedDict
from dataclasses import InitVar, dataclass, field
from datetime import datetime, timedelta
from types import SimpleNamespace

from google.protobuf import duration_pb2, field_mask_pb2, json_format, timestamp_pb2
from grpc import ChannelConnectivity
from grpc.aio import Channel
from jumpstarter_protocol import client_pb2, client_pb2_grpc, jumpstarter_pb2_grpc, kubernetes_pb2, router_pb2_grpc
from pydantic import BaseModel, ConfigDict, Field, computed_field, field_serializer
from rich.text import Text

from jumpstarter.client.selectors import extract_match_labels_filter, selector_contains
from jumpstarter.client.status import status_icon
from jumpstarter.common import ExporterStatus
from jumpstarter.common.grpc import translate_grpc_exceptions

logger = logging.getLogger(__name__)


@dataclass
class WithOptions:
    show_online: bool = False
    show_leases: bool = False
    show_status: bool = False
    show_disabled: bool = False
    show_drivers: bool = False


def add_display_columns(table, options: WithOptions | None = None):
    if options is None:
        options = WithOptions()
    table.add_column("NAME")
    if not options.show_status:
        table.add_column(" ")
    if options.show_disabled:
        table.add_column("ENABLED")
    if options.show_online:
        table.add_column("ONLINE")
    if options.show_status:
        table.add_column("STATUS")
    table.add_column("LABELS")
    if options.show_drivers:
        # A nested group such as "console(serial[0]))," has no space to wrap at;
        # fold it across lines rather than cut it off in a narrow terminal
        table.add_column("DRIVERS", overflow="fold")
    if options.show_leases:
        table.add_column("LEASED BY")
        table.add_column("LEASE STATUS")
        table.add_column("RELEASE TIME")


def add_exporter_row(
    table, exporter, options: WithOptions | None = None, lease_info: tuple[str, str, str] | None = None
):
    if options is None:
        options = WithOptions()
    row_data = []
    row_data.append(exporter.name)
    if not options.show_status:
        row_data.append(exporter.status_icon())
    if options.show_disabled:
        row_data.append("yes" if exporter.enabled else "no")
    if options.show_online:
        row_data.append("yes" if exporter.online else "no")
    if options.show_status:
        status_str = str(exporter.status) if exporter.status else "UNKNOWN"
        row_data.append(status_str)
    labels = exporter.labels
    row_data.append(",".join((f"{k}={v}" for k, v in sorted(labels.items()))))
    if options.show_drivers:
        # Text, not a markup string: driver names are free-form config keys, so
        # one like "serial[console]" must print as written, not be read as a style
        row_data.append(Text(format_driver_tree(exporter.drivers)))
    if options.show_leases:
        if lease_info:
            lease_client, lease_status, expected_release = lease_info
        else:
            lease_client, lease_status, expected_release = "", "Available", ""
        row_data.extend([lease_client, lease_status, expected_release])

    table.add_row(*row_data)


def format_driver_tree(drivers: list[ExporterDriver]) -> str:
    """Render driver paths as one line, each driver's children in parentheses after it.

    The paths arrive with each parent before its children, so the tree keeps
    the order the exporter config gives them. The spaces let a table wrap the
    line between names instead of cutting it off.

    >>> paths = [["dutlink"], ["dutlink", "power"], ["dutlink", "console"], ["ssh"]]
    >>> format_driver_tree([ExporterDriver(path=path, client_class="") for path in paths])
    'dutlink(power, console), ssh'
    """
    tree: dict[str, dict] = {}
    for driver in drivers:
        node = tree
        for name in driver.path:
            node = node.setdefault(name, {})

    def render(node: dict[str, dict]) -> str:
        return ", ".join(f"{name}({render(children)})" if children else name for name, children in node.items())

    return render(tree)


def parse_identifier(identifier: str, kind: str) -> tuple[str, str]:
    segments = identifier.split("/")
    if len(segments) != 4:
        raise ValueError(f"incorrect number of segments in identifier, expecting 4, got {len(segments)}")
    if segments[0] != "namespaces":
        raise ValueError(f"incorrect first segment in identifier, expecting namespaces, got {segments[0]}")
    if segments[2] != kind:
        raise ValueError(f"incorrect third segment in identifier, expecting {kind}, got {segments[2]}")
    return segments[1], segments[3]


def parse_client_identifier(identifier: str) -> tuple[str, str]:
    return parse_identifier(identifier, "clients")


def parse_exporter_identifier(identifier: str) -> tuple[str, str]:
    return parse_identifier(identifier, "exporters")


def parse_lease_identifier(identifier: str) -> tuple[str, str]:
    return parse_identifier(identifier, "leases")


class ExporterDriver(BaseModel):
    """A driver an exporter provides, by the path ``j`` reaches it through."""

    path: list[str]
    client_class: str


class Exporter(BaseModel):
    namespace: str
    name: str
    labels: dict[str, str]
    online: bool = False
    status: ExporterStatus | None = None
    enabled: bool = True
    lease: Lease | None = None
    deprecated_labels: dict[str, str] = Field(default_factory=dict)
    # What the exporter has registered; also empty from a controller that predates the field
    drivers: list[ExporterDriver] = Field(default_factory=list)

    @field_serializer("status", when_used="json")
    def serialize_status(self, status: ExporterStatus | None):
        # emit the status name instead of the raw protobuf integer
        return status.name if status is not None else None

    @classmethod
    def from_protobuf(cls, data: client_pb2.Exporter) -> Exporter:
        namespace, name = parse_exporter_identifier(data.name)
        status = None
        if hasattr(data, "status") and data.status:
            status = ExporterStatus.from_proto(data.status)
        return cls(
            namespace=namespace,
            name=name,
            labels=dict(data.labels),
            online=data.online,
            status=status,
            enabled=data.enabled if data.HasField("enabled") else True,
            deprecated_labels=dict(data.deprecated_labels),
            drivers=[ExporterDriver(path=list(d.path), client_class=d.client_class) for d in data.drivers],
        )

    @classmethod
    def rich_add_columns(cls, table, options: WithOptions | None = None):
        add_display_columns(table, options)

    def rich_add_rows(self, table, options: WithOptions | None = None):
        lease_info = None
        if options and options.show_leases and self.lease:
            lease_client = self.lease.client
            lease_status = self.lease.get_status()
            release_time = ""
            if self.lease.effective_end_time:
                # Ended: use actual end time
                release_time = self.lease.effective_end_time.strftime("%Y-%m-%d %H:%M:%S")
            elif self.lease.effective_begin_time:
                # Active: calculate expected end
                release_time = self.lease.effective_begin_time + self.lease.duration
                release_time = release_time.strftime("%Y-%m-%d %H:%M:%S")
            elif self.lease.begin_time:
                # Scheduled: calculate expected end
                release_time = self.lease.begin_time + self.lease.duration
                release_time = release_time.strftime("%Y-%m-%d %H:%M:%S")
            lease_info = (lease_client, lease_status, release_time)
        elif options and options.show_leases:
            lease_info = ("", "Available", "")
        add_exporter_row(table, self, options, lease_info)

    def status_icon(self) -> str:
        """Return an icon representing the exporter's runtime status.

        Delegates to :func:`jumpstarter.client.status.status_icon` which
        selects emoji or ASCII based on terminal capabilities.
        """
        return status_icon(self.status)

    def rich_add_names(self, names):
        names.append(self.name)


class Lease(BaseModel):
    namespace: str
    name: str
    selector: str
    exporter_name: str | None = None
    tags: dict[str, str] = Field(default_factory=dict)
    context: dict[str, str] = Field(default_factory=dict)
    duration: timedelta
    effective_duration: timedelta | None = None
    begin_time: datetime | None = None
    client: str
    exporter: str
    conditions: list[kubernetes_pb2.Condition]
    effective_begin_time: datetime | None = None
    effective_end_time: datetime | None = None
    deprecated_labels: dict[str, str] = Field(default_factory=dict)
    # The owner's desired sharing intent (Lease.spec.sharedWith). May include names
    # that were denied by exporter access policy or that don't exist. Use this only
    # when surfacing intent (e.g. `jmp share list`); route access decisions through
    # effective_shared_with / is_accessible_by instead.
    shared_with: list[str] = Field(default_factory=list)
    # The controller-derived set actually granted access (Lease.status.sharedWith),
    # after policy/existence filtering. A name in shared_with but not here was denied.
    effective_shared_with: list[str] = Field(default_factory=list)

    model_config = ConfigDict(
        arbitrary_types_allowed=True,
        ser_json_timedelta="float",
    )

    @field_serializer("conditions")
    def serialize_conditions(self, conditions: list[kubernetes_pb2.Condition], _info):
        return [json_format.MessageToDict(condition) for condition in conditions]

    @classmethod
    def from_protobuf(cls, data: client_pb2.Lease) -> Lease:
        namespace, name = parse_lease_identifier(data.name)

        _, client = parse_client_identifier(data.client)
        if data.exporter != "":
            _, exporter = parse_exporter_identifier(data.exporter)
        else:
            exporter = ""

        effective_duration = None
        if data.HasField("effective_duration"):
            effective_duration = data.effective_duration.ToTimedelta()

        begin_time = None
        if data.HasField("begin_time"):
            begin_time = data.begin_time.ToDatetime(
                tzinfo=datetime.now().astimezone().tzinfo,
            )

        effective_begin_time = None
        if data.HasField("effective_begin_time"):
            effective_begin_time = data.effective_begin_time.ToDatetime(
                tzinfo=datetime.now().astimezone().tzinfo,
            )

        effective_end_time = None
        if data.HasField("effective_end_time"):
            effective_end_time = data.effective_end_time.ToDatetime(
                tzinfo=datetime.now().astimezone().tzinfo,
            )

        return cls(
            namespace=namespace,
            name=name,
            selector=data.selector,
            exporter_name=data.exporter_name if data.exporter_name else None,
            tags=dict(data.tags) if data.tags else {},
            context=dict(data.context) if data.context else {},
            duration=data.duration.ToTimedelta(),
            effective_duration=effective_duration,
            begin_time=begin_time,
            client=client,
            exporter=exporter,
            effective_begin_time=effective_begin_time,
            effective_end_time=effective_end_time,
            conditions=list(data.conditions),
            deprecated_labels=dict(data.deprecated_labels),
            shared_with=list(data.shared_with),
            effective_shared_with=list(data.effective_shared_with),
        )

    def is_accessible_by(self, client_name: str) -> bool:
        """Whether client_name may actually connect to this lease.

        Mirrors the controller's Lease.IsAccessibleBy: the owner always has
        access, and shared clients have access only if they survived policy
        filtering (i.e. appear in effective_shared_with, not merely the owner's
        desired shared_with intent).
        """
        return client_name == self.client or client_name in self.effective_shared_with

    @classmethod
    def rich_add_columns(cls, table, **kwargs):
        table.add_column("NAME", no_wrap=True)
        table.add_column("SELECTOR")
        table.add_column("EXPIRES AT")
        table.add_column("REMAINING")
        table.add_column("CLIENT")
        table.add_column("EXPORTER")
        table.add_column("TAGS")
        table.add_column("SHARED WITH")

    def _compute_expires_at(self):
        if self.effective_end_time:
            return self.effective_end_time
        if self.effective_begin_time and self.duration:
            return self.effective_begin_time + self.duration
        if self.begin_time and self.duration:
            return self.begin_time + self.duration
        return None

    @staticmethod
    def _format_remaining(expires_at):
        if expires_at is None:
            return ""
        now = datetime.now(tz=expires_at.tzinfo)
        remaining = expires_at - now
        if remaining.total_seconds() <= 0:
            return "expired"
        days = remaining.days
        hours = remaining.seconds // 3600
        minutes = (remaining.seconds % 3600) // 60
        parts = []
        if days:
            parts.append(f"{days}d")
        if hours:
            parts.append(f"{hours}h")
        if minutes or not parts:
            parts.append(f"{minutes}m")
        return " ".join(parts)

    def rich_add_rows(self, table, viewer: str | None = None):
        expires_at = self._compute_expires_at()
        expires_at_str = expires_at.strftime("%Y-%m-%d %H:%M:%S") if expires_at else ""
        remaining_str = self._format_remaining(expires_at)

        tags_str = ",".join(f"{k}={v}" for k, v in sorted(self.tags.items()))
        # Show the effective (granted) set here: this overview should reflect who
        # actually has access, not unfiltered intent. `jmp share list` renders both.
        shared_str = ",".join(self.effective_shared_with)

        client_str = self.client
        if viewer and viewer != self.client and self.is_accessible_by(viewer):
            client_str = f"{self.client} (shared)"

        table.add_row(
            self.name,
            self.selector,
            expires_at_str,
            remaining_str,
            client_str,
            self.exporter,
            tags_str,
            shared_str,
        )

    def rich_add_names(self, names):
        names.append(self.name)

    @computed_field
    @property
    def status(self) -> str:
        """Derived lease status, also included in serialized output"""
        return self.get_status()

    def get_status(self) -> str:
        """Get the lease status based on conditions"""
        # Check if lease has ended (effective_end_time is set)
        if self.effective_end_time:
            return "Ended"

        if not self.conditions:
            return "Unknown"

        latest_condition = self.conditions[-1]

        if latest_condition.type == "Ready" and latest_condition.status == "True":
            return "In-Use"
        elif latest_condition.type == "Ready" and latest_condition.status == "False":
            return "Waiting"
        elif latest_condition.type == "Expired":
            return "Expired"
        else:
            return latest_condition.reason if latest_condition.reason else "Unknown"


class ExporterList(BaseModel):
    exporters: list[Exporter]
    next_page_token: str | None = Field(exclude=True)
    include_online: bool = Field(default=False, exclude=True)
    include_leases: bool = Field(default=False, exclude=True)
    include_status: bool = Field(default=False, exclude=True)
    include_disabled: bool = Field(default=False, exclude=True)
    include_drivers: bool = Field(default=False, exclude=True)

    @classmethod
    def from_protobuf(cls, data: client_pb2.ListExportersResponse) -> ExporterList:
        return cls(
            exporters=list(map(Exporter.from_protobuf, data.exporters)),
            next_page_token=data.next_page_token,
        )

    def _visible_exporters(self) -> list[Exporter]:
        """Return exporters filtered by enabled status unless include_disabled is set."""
        if self.include_disabled:
            return self.exporters
        return [e for e in self.exporters if e.enabled]

    def _display_options(self) -> WithOptions:
        return WithOptions(
            show_online=self.include_online,
            show_leases=self.include_leases,
            show_status=self.include_status,
            show_disabled=self.include_disabled,
            show_drivers=self.include_drivers,
        )

    def rich_add_columns(self, table):
        Exporter.rich_add_columns(table, self._display_options())

    def rich_add_rows(self, table):
        options = self._display_options()
        for exporter in self._visible_exporters():
            exporter.rich_add_rows(table, options)

    def rich_add_names(self, names):
        for exporter in self._visible_exporters():
            exporter.rich_add_names(names)

    def _dump_exporter(self, exporter, exclude_fields, **kwargs) -> dict:
        return exporter.model_dump(exclude=exclude_fields, **kwargs)

    def _excluded_fields(self) -> set[str]:
        """The exporter fields this listing was not asked to include."""
        included = {
            "lease": self.include_leases,
            "online": self.include_online,
            "status": self.include_status,
            "enabled": self.include_disabled,
            "drivers": self.include_drivers,
        }
        return {name for name, include in included.items() if not include}

    def model_dump_json(self, **kwargs):
        json_kwargs = {k: v for k, v in kwargs.items() if k in {"indent", "separators", "sort_keys", "ensure_ascii"}}

        exclude_fields = self._excluded_fields()

        data = {
            "exporters": [
                self._dump_exporter(exporter, exclude_fields, mode="json")
                for exporter in self._visible_exporters()
            ]
        }
        return json.dumps(data, **json_kwargs)

    def model_dump(self, **kwargs):
        exclude_fields = self._excluded_fields()

        caller_exclude = kwargs.pop("exclude", None)
        if caller_exclude:
            exclude_fields |= set(caller_exclude)

        return {
            "exporters": [
                self._dump_exporter(exporter, exclude_fields, **kwargs)
                for exporter in self._visible_exporters()
            ]
        }


class LeaseList(BaseModel):
    leases: list[Lease]
    next_page_token: str | None = Field(exclude=True)

    @classmethod
    def from_protobuf(cls, data: client_pb2.ListLeasesResponse) -> LeaseList:
        return cls(
            leases=list(map(Lease.from_protobuf, data.leases)),
            next_page_token=data.next_page_token,
        )

    @classmethod
    def rich_add_columns(cls, table, **kwargs):
        Lease.rich_add_columns(table, **kwargs)

    def rich_add_rows(self, table, viewer: str | None = None):
        for lease in self.leases:
            lease.rich_add_rows(table, viewer=viewer)

    def rich_add_names(self, names):
        for lease in self.leases:
            lease.rich_add_names(names)

    def filter_by_selector(self, filter_selector: str | None) -> LeaseList:
        """Filter leases client-side by matching against their selector.

        This handles matchExpressions that are not supported by the current server-side filtering.
        Note: Pagination token is cleared since server pagination becomes invalid after client-side filtering.
        """
        if not filter_selector:
            return self
        filtered = []
        for lease in self.leases:
            try:
                if selector_contains(lease.selector, filter_selector):
                    filtered.append(lease)
            except ValueError as error:
                logger.warning(
                    "skipping lease %s: cannot evaluate filter %r against selector %r: %s",
                    lease.name,
                    filter_selector,
                    lease.selector,
                    error,
                )
        return LeaseList(leases=filtered, next_page_token=None)

    def filter_by_client(self, client_name: str) -> LeaseList:
        filtered = [lease for lease in self.leases if lease.is_accessible_by(client_name)]
        return LeaseList(leases=filtered, next_page_token=None)


@dataclass(kw_only=True, slots=True)
class ClientService:
    channel: Channel
    namespace: str
    stub: client_pb2_grpc.ClientServiceStub = field(init=False)

    def __post_init__(self):
        self.stub = client_pb2_grpc.ClientServiceStub(channel=self.channel)

    async def GetExporter(self, *, name: str, show_hidden_labels: bool = False, timeout: float | None = None):
        with translate_grpc_exceptions():
            exporter = await self.stub.GetExporter(
                client_pb2.GetExporterRequest(
                    name=f"namespaces/{self.namespace}/exporters/{name}",
                    show_hidden_labels=show_hidden_labels,
                ),
                timeout=timeout,
            )
        return Exporter.from_protobuf(exporter)

    async def ListExporters(
        self,
        *,
        page_size: int | None = None,
        page_token: str | None = None,
        filter: str | None = None,
        show_hidden_labels: bool = False,
    ):
        with translate_grpc_exceptions():
            exporters = await self.stub.ListExporters(
                client_pb2.ListExportersRequest(  # type: ignore[call-arg]
                    parent=f"namespaces/{self.namespace}",
                    page_size=page_size,  # ty: ignore[invalid-argument-type]
                    page_token=page_token,  # ty: ignore[invalid-argument-type]
                    filter=filter,  # ty: ignore[invalid-argument-type]
                    show_hidden_labels=show_hidden_labels,
                )
            )
        return ExporterList.from_protobuf(exporters)

    async def GetLease(self, *, name: str, timeout: float | None = None):
        with translate_grpc_exceptions():
            lease = await self.stub.GetLease(
                client_pb2.GetLeaseRequest(
                    name=f"namespaces/{self.namespace}/leases/{name}",
                ),
                timeout=timeout,
            )
        return Lease.from_protobuf(lease)

    async def ListLeases(
        self,
        *,
        page_size: int | None = None,
        page_token: str | None = None,
        filter: str | None = None,
        only_active: bool = True,
        tag_filter: str | None = None,
    ):
        with translate_grpc_exceptions():
            leases = await self.stub.ListLeases(
                client_pb2.ListLeasesRequest(  # type: ignore[call-arg]
                    parent=f"namespaces/{self.namespace}",
                    page_size=page_size,  # ty: ignore[invalid-argument-type]
                    page_token=page_token,  # ty: ignore[invalid-argument-type]
                    filter=extract_match_labels_filter(filter),  # ty: ignore[invalid-argument-type]
                    only_active=only_active,
                    tag_filter=tag_filter or "",
                )
            )
        return LeaseList.from_protobuf(leases)

    async def CreateLease(
        self,
        *,
        selector: str | None,
        duration: timedelta,
        exporter_name: str | None = None,
        begin_time: datetime | None = None,
        lease_id: str | None = None,
        tags: dict[str, str] | None = None,
        allow_disabled: bool = False,
        context: dict[str, str] | None = None,
        shared_with: list[str] | None = None,
        timeout: float | None = None,
    ):
        duration_pb = duration_pb2.Duration()
        duration_pb.FromTimedelta(duration)

        lease_pb = client_pb2.Lease(
            duration=duration_pb,
            selector=selector or "",
            exporter_name=exporter_name or "",
            allow_disabled=allow_disabled,
        )

        if tags:
            for k, v in tags.items():
                lease_pb.tags[k] = v

        if context:
            for k, v in context.items():
                lease_pb.context[k] = v

        if shared_with:
            lease_pb.shared_with.extend(shared_with)

        if begin_time:
            timestamp_pb = timestamp_pb2.Timestamp()
            timestamp_pb.FromDatetime(begin_time)
            lease_pb.begin_time.CopyFrom(timestamp_pb)

        with translate_grpc_exceptions():
            lease = await self.stub.CreateLease(
                client_pb2.CreateLeaseRequest(
                    parent=f"namespaces/{self.namespace}",
                    lease=lease_pb,
                    lease_id=lease_id or "",
                ),
                timeout=timeout,
            )
        return Lease.from_protobuf(lease)

    async def UpdateLease(
        self,
        *,
        name: str,
        duration: timedelta | None = None,
        begin_time: datetime | None = None,
        client: str | None = None,
        add_shared_with: list[str] | None = None,
        remove_shared_with: list[str] | None = None,
    ):
        lease_pb = client_pb2.Lease(
            name=f"namespaces/{self.namespace}/leases/{name}",
        )

        update_fields = []

        if duration is not None:
            duration_pb = duration_pb2.Duration()
            duration_pb.FromTimedelta(duration)
            lease_pb.duration.CopyFrom(duration_pb)
            update_fields.append("duration")

        if begin_time is not None:
            timestamp_pb = timestamp_pb2.Timestamp()
            timestamp_pb.FromDatetime(begin_time)
            lease_pb.begin_time.CopyFrom(timestamp_pb)
            update_fields.append("begin_time")

        if client is not None:
            lease_pb.client = client
            update_fields.append("client")

        has_share_changes = bool(add_shared_with) or bool(remove_shared_with)

        if not update_fields and not has_share_changes:
            raise ValueError(
                "At least one of duration, begin_time, client, add_shared_with, or remove_shared_with must be provided"
            )

        update_mask = field_mask_pb2.FieldMask()
        if update_fields:
            update_mask.FromJsonString(",".join(update_fields))

        req = client_pb2.UpdateLeaseRequest(
            lease=lease_pb,
            update_mask=update_mask,
        )
        if add_shared_with:
            req.add_shared_with.extend(add_shared_with)
        if remove_shared_with:
            req.remove_shared_with.extend(remove_shared_with)

        with translate_grpc_exceptions():
            lease = await self.stub.UpdateLease(req)
        return Lease.from_protobuf(lease)

    async def DeleteLease(self, *, name: str, timeout: float | None = None):
        with translate_grpc_exceptions():
            await self.stub.DeleteLease(
                client_pb2.DeleteLeaseRequest(
                    name=f"namespaces/{self.namespace}/leases/{name}",
                ),
                timeout=timeout,
            )

    async def RotateToken(self) -> str:
        with translate_grpc_exceptions():
            response = await self.stub.RotateToken(
                client_pb2.RotateTokenRequest(
                    parent=f"namespaces/{self.namespace}",
                )
            )
        return response.token


@dataclass(frozen=True, slots=True)
class MultipathExporterStub:
    """
    Multipath ExporterServiceStub

    Connecting to exporter service using multiple channels.
    All channels are tried in sequence, and the first one ready
    is used, prioritizing channels in the front.
    """

    channels: InitVar[list[Channel]]

    __stubs: dict[Channel, SimpleNamespace] = field(init=False, default_factory=OrderedDict)

    def __post_init__(self, channels):
        for channel in channels:
            stub = SimpleNamespace()
            jumpstarter_pb2_grpc.ExporterServiceStub.__init__(stub, channel)  # type: ignore[arg-type]  # ty: ignore[too-many-positional-arguments]
            router_pb2_grpc.RouterServiceStub.__init__(stub, channel)  # type: ignore[arg-type]  # ty: ignore[too-many-positional-arguments]
            self.__stubs[channel] = stub

    def __getattr__(self, name):
        for channel, stub in self.__stubs.items():
            # find the first channel that's ready
            if channel.get_state(try_to_connect=True) == ChannelConnectivity.READY:
                return getattr(stub, name)
        # or fallback to the last channel (via router)
        return getattr(next(reversed(self.__stubs.values())), name)
