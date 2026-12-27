import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch

import click
import pytest
from click.testing import CliRunner
from jumpstarter_cli_common.opt import parse_comma_separated
from jumpstarter_protocol import client_pb2

from jumpstarter_cli.get import get, get_leases

from jumpstarter.client.grpc import Exporter, ExporterList, Lease, LeaseList
from jumpstarter.config.client import ClientConfigV1Alpha1, ClientConfigV1Alpha1Drivers
from jumpstarter.config.common import ObjectMeta


class TestParseWith:
    """Test the generic parse_comma_separated function with --with specific validation."""

    @property
    def allowed_values(self):
        """Allowed values for --with option"""
        return {"leases", "online"}

    def test_single_option(self):
        """Test parsing a single option"""
        result = parse_comma_separated(None, None, "leases", self.allowed_values)
        assert result == ["leases"]

    def test_multiple_options(self):
        """Test parsing multiple comma-separated options"""
        result = parse_comma_separated(None, None, "leases,online", self.allowed_values)
        assert result == ["leases", "online"]

    def test_options_with_spaces(self):
        """Test parsing options with spaces around commas"""
        result = parse_comma_separated(None, None, "leases, online", self.allowed_values)
        assert result == ["leases", "online"]

    def test_empty_value(self):
        """Test parsing empty or None value"""
        assert parse_comma_separated(None, None, None, self.allowed_values) == []
        assert parse_comma_separated(None, None, "", self.allowed_values) == []

    def test_invalid_options_raise_error(self):
        """Test that invalid options raise click.BadParameter"""
        with pytest.raises(
            click.BadParameter,
            match="Invalid value\\(s\\) \\['unknown', 'invalid'\\]. Allowed values are: leases, online"
        ):
            parse_comma_separated(None, None, "unknown,online,invalid", self.allowed_values)

        with pytest.raises(
            click.BadParameter,
            match="Invalid value\\(s\\) \\['invalid'\\]. Allowed values are: leases, online"
        ):
            parse_comma_separated(None, None, "online,invalid", self.allowed_values)

    def test_repeated_flags_tuple_input(self):
        """Test parsing multiple flags as tuple (--with a --with b)"""
        result = parse_comma_separated(None, None, ("leases", "online"), self.allowed_values)
        assert result == ["leases", "online"]

    def test_mixed_csv_and_repeated_flags(self):
        """Test mixing CSV and repeated flags"""
        result = parse_comma_separated(None, None, ("leases,online", "leases"), self.allowed_values)
        assert result == ["leases", "online"]  # deduplicated

    def test_normalization_lowercase(self):
        """Test that values are normalized to lowercase"""
        result = parse_comma_separated(None, None, "LEASES,Online", self.allowed_values)
        assert result == ["leases", "online"]

    def test_whitespace_stripping(self):
        """Test that whitespace is stripped from values"""
        result = parse_comma_separated(None, None, " leases , online ", self.allowed_values)
        assert result == ["leases", "online"]

    def test_empty_tokens_dropped(self):
        """Test that empty tokens are dropped"""
        result = parse_comma_separated(None, None, "leases,,online,", self.allowed_values)
        assert result == ["leases", "online"]

    def test_deduplication_preserves_order(self):
        """Test that deduplication preserves first occurrence order"""
        result = parse_comma_separated(None, None, "online,leases,online,leases", self.allowed_values)
        assert result == ["online", "leases"]

    def test_empty_string_in_tuple(self):
        """Test handling empty strings in tuple"""
        result = parse_comma_separated(None, None, ("", "leases", ""), self.allowed_values)
        assert result == ["leases"]

    def test_complex_mixed_input(self):
        """Test complex input with CSV, repeated flags, whitespace, and case variation"""
        result = parse_comma_separated(None, None, (" LEASES, online ", "Online", "leases,"), self.allowed_values)
        assert result == ["leases", "online"]

    def test_no_validation_mode(self):
        """Test that arbitrary values are accepted when allowed_values=None"""
        result = parse_comma_separated(None, None, "arbitrary,values,anything", None)
        assert result == ["arbitrary", "values", "anything"]

    def test_case_normalization_disabled(self):
        """Test that case normalization can be disabled"""
        result = parse_comma_separated(None, None, "LEASES,Online", {"LEASES", "Online"}, normalize_case=False)
        assert result == ["LEASES", "Online"]


class TestGetExportersLogic:
    def create_test_config(self):
        """Create a mock config for testing"""
        config = Mock(spec=ClientConfigV1Alpha1)
        return config

    def create_test_exporters(self, include_leases=False, include_online_status=False):
        """Create test exporters with optional lease data"""
        exporters = [
            Exporter(
                namespace="default",
                name="exporter-1",
                labels={"type": "device", "env": "test"},
                online=True
            ),
            Exporter(
                namespace="default",
                name="exporter-2",
                labels={"type": "server", "env": "prod"},
                online=False
            )
        ]

        if include_leases:
            # Add lease to first exporter
            lease = Mock(spec=Lease)
            lease.client = "test-client"
            lease.get_status.return_value = "Active"
            lease.effective_begin_time = Mock()
            lease.effective_begin_time.strftime.return_value = "2023-01-01 10:00:00"
            exporters[0].lease = lease

        return ExporterList(
            exporters=exporters,
            next_page_token=None,
            include_online=include_online_status,
            include_leases=include_leases
        )

    def test_with_options_parsing_leases(self):
        """Test that 'leases' in with_options is parsed correctly"""
        with_options = ("leases",)

        include_leases = "leases" in with_options
        include_online = "online" in with_options

        assert include_leases is True
        assert include_online is False

    def test_with_options_parsing_online(self):
        """Test that 'online' in with_options is parsed correctly"""
        with_options = ("online",)

        include_leases = "leases" in with_options
        include_online = "online" in with_options

        assert include_leases is False
        assert include_online is True

    def test_with_options_parsing_both(self):
        """Test that both 'leases' and 'online' in with_options are parsed correctly"""
        with_options = ("leases", "online")

        include_leases = "leases" in with_options
        include_online = "online" in with_options

        assert include_leases is True
        assert include_online is True

    def test_with_options_parsing_empty(self):
        """Test that empty with_options are parsed correctly"""
        with_options = ()

        include_leases = "leases" in with_options
        include_online = "online" in with_options

        assert include_leases is False
        assert include_online is False

    def test_with_options_parsing_unknown(self):
        """Test that the parse_with function now validates and rejects unknown options"""
        # This test verifies that the new parse_with function would reject unknown options
        # The actual CLI behavior now validates input, so unknown options cause failures
        # This test documents the expected behavior change
        # Test is no longer relevant since parse_with now validates input

    def test_exporter_list_creation_basic(self):
        """Test creating ExporterList with basic exporters"""
        exporters = self.create_test_exporters()

        assert isinstance(exporters, ExporterList)
        assert len(exporters.exporters) == 2
        assert exporters.include_online is False
        assert exporters.include_leases is False

    def test_exporter_list_creation_with_options(self):
        """Test creating ExporterList with various options"""
        exporters = self.create_test_exporters(include_leases=True, include_online_status=True)

        assert isinstance(exporters, ExporterList)
        assert len(exporters.exporters) == 2
        assert exporters.include_online is True
        assert exporters.include_leases is True


class TestGetExportersCallsPaginatedMethod:
    def test_get_exporters_calls_list_exporters(self):
        from unittest.mock import patch

        config = Mock()
        config.list_exporters.return_value = ExporterList(
            exporters=[], next_page_token=None
        )

        from jumpstarter_cli.get import get_exporters

        with patch("jumpstarter_cli.get.model_print"):
            assert get_exporters.callback is not None
            get_exporters.callback.__wrapped__.__wrapped__(  # ty: ignore[missing-attribute]
                config=config, selector=None, output="text", with_options=[], allow_disabled=False,
                show_hidden_labels=False, page_size=100,
            )

        config.list_exporters.assert_called_once_with(
            filter=None, include_leases=False, include_online=False, include_status=False, include_disabled=False,
            include_drivers=False, show_hidden_labels=False, page_size=100,
        )

    def test_get_leases_calls_list_leases(self):
        from unittest.mock import patch

        lease_list = LeaseList(leases=[], next_page_token=None)

        config = Mock()
        config.list_leases.return_value = lease_list

        from jumpstarter_cli.get import get_leases

        with patch("jumpstarter_cli.get.model_print"):
            assert get_leases.callback is not None
            get_leases.callback.__wrapped__.__wrapped__(  # ty: ignore[missing-attribute]
                config=config, selector=None, output="text", show_all=False, all_clients=False, tag_filter=None,
                page_size=100,
            )

        config.list_leases.assert_called_once_with(filter=None, only_active=True, tag_filter=None, page_size=100)

    def test_get_exporters_passes_custom_page_size(self):
        from unittest.mock import patch

        config = Mock()
        config.list_exporters.return_value = ExporterList(
            exporters=[], next_page_token=None
        )

        from jumpstarter_cli.get import get_exporters

        with patch("jumpstarter_cli.get.model_print"):
            assert get_exporters.callback is not None
            get_exporters.callback.__wrapped__.__wrapped__(  # ty: ignore[missing-attribute]
                config=config, selector=None, output="text", with_options=[], allow_disabled=False,
                show_hidden_labels=False, page_size=5,
            )

        config.list_exporters.assert_called_once_with(
            filter=None, include_leases=False, include_online=False, include_status=False, include_disabled=False,
            include_drivers=False, show_hidden_labels=False, page_size=5,
        )

    def test_get_leases_passes_custom_page_size(self):
        from unittest.mock import patch

        lease_list = LeaseList(leases=[], next_page_token=None)

        config = Mock()
        config.list_leases.return_value = lease_list

        from jumpstarter_cli.get import get_leases

        with patch("jumpstarter_cli.get.model_print"):
            assert get_leases.callback is not None
            get_leases.callback.__wrapped__.__wrapped__(  # ty: ignore[missing-attribute]
                config=config, selector=None, output="text", show_all=False, all_clients=False, tag_filter=None,
                page_size=10,
            )

        config.list_leases.assert_called_once_with(filter=None, only_active=True, tag_filter=None, page_size=10)


class TestGetExportersIntegration:
    """Integration tests for data flow"""

    def test_exporter_to_exporter_list_flow(self):
        """Test the data flow from individual Exporter objects to ExporterList"""
        # Create individual exporters
        exporter1 = Exporter(
            namespace="lab-1",
            name="rpi-device-001",
            labels={"device": "raspberry-pi", "location": "rack-1"},
            online=True
        )
        exporter2 = Exporter(
            namespace="lab-1",
            name="server-001",
            labels={"device": "server", "location": "rack-2"},
            online=False
        )

        # Create ExporterList
        exporter_list = ExporterList(
            exporters=[exporter1, exporter2],
            next_page_token=None,
            include_online=True,
            include_leases=False
        )

        # Verify the list contains the exporters and has correct options
        assert len(exporter_list.exporters) == 2
        assert exporter_list.exporters[0].name == "rpi-device-001"
        assert exporter_list.exporters[1].name == "server-001"
        assert exporter_list.include_online is True
        assert exporter_list.include_leases is False


class TestGetLeasesLogic:
    """Tests for get leases command logic (simulating server-side filtering)"""

    def create_test_lease(self, namespace="default", name="lease-1", status="In-Use",
                          effective_begin_time=None, effective_end_time=None,
                          duration=timedelta(hours=1)):
        """Create a mock lease for testing"""
        lease = Mock(spec=Lease)
        lease.namespace = namespace
        lease.name = name
        lease.client = "test-client"
        lease.exporter = "test-exporter"
        lease.get_status.return_value = status
        lease.effective_begin_time = effective_begin_time
        lease.effective_end_time = effective_end_time
        lease.duration = duration
        lease.effective_duration = timedelta(minutes=30) if effective_begin_time else None
        lease.begin_time = None
        return lease

    def test_only_active_excludes_expired_leases(self):
        """Test that server returns only active leases when only_active=True"""
        # When only_active=True, server returns only active lease
        active_lease = self.create_test_lease(
            name="active-lease",
            status="In-Use",
            effective_begin_time=datetime(2023, 1, 1, 10, 0, 0, tzinfo=UTC)
        )

        leases_from_server = LeaseList(leases=[active_lease], next_page_token=None)

        assert len(leases_from_server.leases) == 1
        assert leases_from_server.leases[0].name == "active-lease"
        assert leases_from_server.leases[0].get_status() == "In-Use"

    def test_show_all_includes_expired_leases(self):
        """Test that server returns all leases including expired when only_active=False"""
        # When only_active=False, server returns both active and expired
        active_lease = self.create_test_lease(
            name="active-lease",
            status="In-Use",
            effective_begin_time=datetime(2023, 1, 1, 10, 0, 0, tzinfo=UTC)
        )
        expired_lease = self.create_test_lease(
            name="expired-lease",
            status="Expired",
            effective_begin_time=datetime(2023, 1, 1, 8, 0, 0, tzinfo=UTC),
            effective_end_time=datetime(2023, 1, 1, 9, 0, 0, tzinfo=UTC)
        )

        leases_from_server = LeaseList(leases=[active_lease, expired_lease], next_page_token=None)

        assert len(leases_from_server.leases) == 2
        assert leases_from_server.leases[0].name == "active-lease"
        assert leases_from_server.leases[1].name == "expired-lease"

    def test_multiple_active_leases_returned(self):
        """Test that server returns all active leases when only_active=True"""
        # Server returns multiple active leases (different statuses but all non-expired)
        lease1 = self.create_test_lease(
            name="lease-1",
            status="In-Use",
            effective_begin_time=datetime(2023, 1, 1, 10, 0, 0, tzinfo=UTC)
        )
        lease2 = self.create_test_lease(
            name="lease-2",
            status="Waiting",
            effective_begin_time=datetime(2023, 1, 1, 11, 0, 0, tzinfo=UTC)
        )
        lease3 = self.create_test_lease(
            name="lease-3",
            status="In-Use",
            effective_begin_time=datetime(2023, 1, 1, 12, 0, 0, tzinfo=UTC)
        )

        leases_from_server = LeaseList(leases=[lease1, lease2, lease3], next_page_token=None)

        assert len(leases_from_server.leases) == 3
        assert all(lease.get_status() != "Expired" for lease in leases_from_server.leases)

    def test_all_expired_when_show_all(self):
        """Test that server can return only expired leases when only_active=False"""
        # When only_active=False and all leases happen to be expired
        expired1 = self.create_test_lease(
            name="expired-1",
            status="Expired",
            effective_end_time=datetime(2023, 1, 1, 8, 0, 0, tzinfo=UTC)
        )
        expired2 = self.create_test_lease(
            name="expired-2",
            status="Expired",
            effective_end_time=datetime(2023, 1, 1, 9, 0, 0, tzinfo=UTC)
        )

        leases_from_server = LeaseList(leases=[expired1, expired2], next_page_token=None)

        assert len(leases_from_server.leases) == 2
        assert all(lease.get_status() == "Expired" for lease in leases_from_server.leases)

    def test_empty_lease_list(self):
        """Test that server can return empty lease list"""
        leases_from_server = LeaseList(leases=[], next_page_token=None)

        assert len(leases_from_server.leases) == 0


class TestGetLeasesShortFlags:
    def test_get_leases_accepts_short_a_flag(self):
        from .get import get_leases

        all_option = next(
            param for param in get_leases.params if param.name == "show_all"
        )
        assert "-a" in all_option.opts

    def test_get_leases_accepts_optional_name_argument(self):
        from .get import get_leases

        name_arg = next(param for param in get_leases.params if param.name == "name")
        assert name_arg.required is False


assert get_leases.callback is not None
_unwrapped_get_leases = get_leases.callback.__wrapped__.__wrapped__  # ty: ignore[missing-attribute]


class TestGetLeasesClientFiltering:
    def _make_lease(self, name, client="my-client"):
        return Lease(
            namespace="default",
            name=name,
            selector="",
            exporter_name=None,
            duration=timedelta(minutes=30),
            effective_duration=None,
            begin_time=None,
            client=client,
            exporter="test-exporter",
            conditions=[],
            effective_begin_time=None,
            effective_end_time=None,
        )

    def _make_config(self, leases):
        config = Mock()
        config.metadata = type("Metadata", (), {"name": "my-client"})()
        config.list_leases = Mock(return_value=LeaseList(leases=leases, next_page_token=None))
        return config

    def test_default_shows_only_own_active_leases(self):
        from unittest.mock import patch

        my_lease = self._make_lease("my-lease", client="my-client")
        other_lease = self._make_lease("other-lease", client="other-client")
        config = self._make_config([my_lease, other_lease])

        with patch("jumpstarter_cli.get.model_print") as mock_print:
            _unwrapped_get_leases(
                config=config, selector=None, output=None, show_all=False, all_clients=False, tag_filter=None,
                page_size=100,
            )

        printed_leases = mock_print.call_args[0][0]
        assert len(printed_leases.leases) == 1
        assert printed_leases.leases[0].name == "my-lease"
        config.list_leases.assert_called_once_with(filter=None, only_active=True, tag_filter=None, page_size=100)

    def test_all_flag_requests_inactive_leases_own_only(self):
        from unittest.mock import patch

        my_lease = self._make_lease("my-lease", client="my-client")
        other_lease = self._make_lease("other-lease", client="other-client")
        config = self._make_config([my_lease, other_lease])

        with patch("jumpstarter_cli.get.model_print") as mock_print:
            _unwrapped_get_leases(
                config=config, selector=None, output=None, show_all=True, all_clients=False, tag_filter=None,
                page_size=100,
            )

        printed_leases = mock_print.call_args[0][0]
        assert len(printed_leases.leases) == 1
        assert printed_leases.leases[0].name == "my-lease"
        config.list_leases.assert_called_once_with(filter=None, only_active=False, tag_filter=None, page_size=100)

    def test_all_clients_shows_everyone_active(self):
        from unittest.mock import patch

        my_lease = self._make_lease("my-lease", client="my-client")
        other_lease = self._make_lease("other-lease", client="other-client")
        config = self._make_config([my_lease, other_lease])

        with patch("jumpstarter_cli.get.model_print") as mock_print:
            _unwrapped_get_leases(
                config=config, selector=None, output=None, show_all=False, all_clients=True, tag_filter=None,
                page_size=100,
            )

        printed_leases = mock_print.call_args[0][0]
        assert len(printed_leases.leases) == 2
        config.list_leases.assert_called_once_with(filter=None, only_active=True, tag_filter=None, page_size=100)

    def test_all_and_all_clients_shows_everything(self):
        from unittest.mock import patch

        my_lease = self._make_lease("my-lease", client="my-client")
        other_lease = self._make_lease("other-lease", client="other-client")
        config = self._make_config([my_lease, other_lease])

        with patch("jumpstarter_cli.get.model_print") as mock_print:
            _unwrapped_get_leases(
                config=config, selector=None, output=None, show_all=True, all_clients=True, tag_filter=None,
                page_size=100,
            )

        printed_leases = mock_print.call_args[0][0]
        assert len(printed_leases.leases) == 2
        config.list_leases.assert_called_once_with(filter=None, only_active=False, tag_filter=None, page_size=100)


class TestGetLeaseByName:
    def _make_lease(self, name, client="my-client"):
        return Lease(
            namespace="default",
            name=name,
            selector="board-type=qc8775",
            exporter_name=None,
            duration=timedelta(minutes=30),
            effective_duration=None,
            begin_time=None,
            client=client,
            exporter="qti-snapdragon-ride4-sa8775p-03",
            conditions=[],
            effective_begin_time=None,
            effective_end_time=None,
        )

    def _make_config(self, lease):
        config = Mock()
        config.metadata = type("Metadata", (), {"name": "my-client"})()
        config.get_lease = Mock(return_value=lease)
        config.list_leases = Mock()
        return config

    def test_get_lease_by_name_calls_get_lease(self):
        from unittest.mock import patch

        lease = self._make_lease("01a0153c-277c-7992-9476-8ff0f68ba6f8")
        config = self._make_config(lease)

        with patch("jumpstarter_cli.get.model_print") as mock_print:
            _unwrapped_get_leases(
                config=config, selector=None, output="yaml", show_all=False, all_clients=False,
                tag_filter=None, page_size=100, name=lease.name,
            )

        config.get_lease.assert_called_once_with(name=lease.name)
        config.list_leases.assert_not_called()
        printed = mock_print.call_args[0][0]
        assert printed is lease
        assert printed.exporter == "qti-snapdragon-ride4-sa8775p-03"

    def test_get_lease_by_name_shows_other_clients_lease(self):
        from unittest.mock import patch

        lease = self._make_lease("other-lease", client="other-client")
        config = self._make_config(lease)

        with patch("jumpstarter_cli.get.model_print") as mock_print:
            _unwrapped_get_leases(
                config=config, selector=None, output=None, show_all=False, all_clients=False,
                tag_filter=None, page_size=100, name=lease.name,
            )

        printed = mock_print.call_args[0][0]
        assert printed.client == "other-client"
        config.list_leases.assert_not_called()

    def test_get_lease_by_name_rejects_selector(self):
        config = self._make_config(self._make_lease("lease-1"))

        with pytest.raises(click.UsageError, match="NAME cannot be combined"):
            _unwrapped_get_leases(
                config=config, selector="board-type=qc8775", output=None, show_all=False,
                all_clients=False, tag_filter=None, page_size=100, name="lease-1",
            )

        config.get_lease.assert_not_called()
        config.list_leases.assert_not_called()

    def test_get_lease_by_name_rejects_tag_filter(self):
        config = self._make_config(self._make_lease("lease-1"))

        with pytest.raises(click.UsageError, match="NAME cannot be combined"):
            _unwrapped_get_leases(
                config=config, selector=None, output=None, show_all=False,
                all_clients=False, tag_filter="build=1234", page_size=100, name="lease-1",
            )

        config.get_lease.assert_not_called()
        config.list_leases.assert_not_called()


_LISTED_DRIVERS = [
    (["dutlink"], "jumpstarter_driver_dutlink.client.DutlinkClient"),
    (["dutlink", "power"], "jumpstarter_driver_power.client.PowerClient"),
    (["dutlink", "console"], "jumpstarter_driver_pyserial.client.PySerialClient"),
    (["ssh"], "jumpstarter_driver_network.client.SSHClient"),
    # Brackets would be read as rich markup and swallowed
    (["serial[console]"], "jumpstarter_driver_pyserial.client.PySerialClient"),
]


class TestGetExportersDrivers:
    """`jmp get exporters --with drivers`, from the controller's ListExporters response to the output."""

    @pytest.fixture
    def invoke(self):
        config = ClientConfigV1Alpha1(
            alias="test",
            metadata=ObjectMeta(namespace="default", name="test"),
            endpoint="jumpstarter.example.com:443",
            token="token",
            drivers=ClientConfigV1Alpha1Drivers(allow=[], unsafe=False),
        )
        stub = Mock()
        stub.ListExporters = AsyncMock(
            return_value=client_pb2.ListExportersResponse(
                exporters=[
                    client_pb2.Exporter(
                        name="namespaces/default/exporters/board",
                        drivers=[
                            client_pb2.ExporterDriver(path=path, client_class=cls) for path, cls in _LISTED_DRIVERS
                        ],
                    )
                ]
            )
        )
        loader = Mock()
        loader.load.return_value = config
        with (
            patch("jumpstarter_cli_common.config.ClientConfigV1Alpha1", loader),
            patch("jumpstarter.config.client.ClientConfigV1Alpha1.channel", AsyncMock(return_value=Mock())),
            patch("jumpstarter.client.grpc.client_pb2_grpc.ClientServiceStub", return_value=stub),
        ):
            yield lambda *args, columns=80: CliRunner().invoke(
                get, ["exporters", "--client", "test", *args], env={"COLUMNS": str(columns)}
            )

    @pytest.mark.parametrize("with_drivers", [False, True])
    def test_table(self, invoke, with_drivers):
        result = invoke(*(["--with", "drivers"] if with_drivers else []))
        assert result.exit_code == 0, result.output
        assert ("DRIVERS" in result.output) is with_drivers
        assert ("dutlink(power, console), ssh, serial[console]" in result.output) is with_drivers

    def test_table_narrow_terminal(self, invoke):
        # 30 columns leave DRIVERS narrower than "serial[console]", which must fold onto the next line, not be cut off
        result = invoke("--with", "drivers", columns=30)
        assert result.exit_code == 0, result.output
        header, *rows = result.output.splitlines()
        start = header.index("DRIVERS")
        assert "".join(row[start:] for row in rows).replace(" ", "") == "dutlink(power,console),ssh,serial[console]"

    @pytest.mark.parametrize("with_drivers", [False, True])
    def test_json(self, invoke, with_drivers):
        result = invoke("-o", "json", *(["--with", "drivers"] if with_drivers else []))
        assert result.exit_code == 0, result.output
        expected = [
            {"path": ["dutlink"], "client_class": "jumpstarter_driver_dutlink.client.DutlinkClient"},
            {"path": ["dutlink", "power"], "client_class": "jumpstarter_driver_power.client.PowerClient"},
            {"path": ["dutlink", "console"], "client_class": "jumpstarter_driver_pyserial.client.PySerialClient"},
            {"path": ["ssh"], "client_class": "jumpstarter_driver_network.client.SSHClient"},
            {"path": ["serial[console]"], "client_class": "jumpstarter_driver_pyserial.client.PySerialClient"},
        ]
        assert json.loads(result.output)["exporters"][0].get("drivers") == (expected if with_drivers else None)
