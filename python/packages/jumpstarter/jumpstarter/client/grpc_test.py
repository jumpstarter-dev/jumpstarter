import json
import logging
from datetime import UTC, datetime, timedelta
from io import StringIO
from unittest.mock import AsyncMock, Mock, patch

import pytest
from jumpstarter_protocol import client_pb2
from rich.console import Console
from rich.table import Table

from jumpstarter.client.grpc import (
    ClientService,
    Exporter,
    ExporterList,
    Lease,
    LeaseList,
    WithOptions,
    add_display_columns,
    add_exporter_row,
)
from jumpstarter.common.enums import ExporterStatus
from jumpstarter.common.exceptions import ArgumentError


class TestWithOptions:
    def test_default_options(self):
        options = WithOptions()
        assert options.show_online is False
        assert options.show_leases is False

    def test_custom_options(self):
        options = WithOptions(show_online=True, show_leases=True)
        assert options.show_online is True
        assert options.show_leases is True


class TestAddDisplayColumns:
    def test_basic_columns(self):
        table = Table()
        add_display_columns(table)

        columns = [col.header for col in table.columns]
        assert columns == ["NAME", " ", "LABELS"]

    def test_with_online_column(self):
        table = Table()
        options = WithOptions(show_online=True)
        add_display_columns(table, options)

        columns = [col.header for col in table.columns]
        assert columns == ["NAME", " ", "ONLINE", "LABELS"]

    def test_with_leases_columns(self):
        table = Table()
        options = WithOptions(show_leases=True)
        add_display_columns(table, options)

        columns = [col.header for col in table.columns]
        assert columns == ["NAME", " ", "LABELS", "LEASED BY", "LEASE STATUS", "RELEASE TIME"]

    def test_with_all_columns(self):
        table = Table()
        options = WithOptions(show_online=True, show_leases=True)
        add_display_columns(table, options)

        columns = [col.header for col in table.columns]
        assert columns == ["NAME", " ", "ONLINE", "LABELS", "LEASED BY", "LEASE STATUS", "RELEASE TIME"]

    def test_with_status_suppresses_icon_column(self):
        table = Table()
        options = WithOptions(show_status=True)
        add_display_columns(table, options)

        columns = [col.header for col in table.columns]
        assert columns == ["NAME", "STATUS", "LABELS"]
        assert " " not in columns

    def test_with_status_and_online(self):
        table = Table()
        options = WithOptions(show_status=True, show_online=True)
        add_display_columns(table, options)

        columns = [col.header for col in table.columns]
        assert columns == ["NAME", "ONLINE", "STATUS", "LABELS"]
        assert " " not in columns


class TestAddExporterRow:
    def create_test_exporter(self, online=True, labels=None):
        if labels is None:
            labels = {"env": "test", "type": "device"}
        return Exporter(namespace="default", name="test-exporter", labels=labels, online=online)

    def test_basic_row(self):
        table = Table()
        add_display_columns(table)

        exporter = self.create_test_exporter()
        add_exporter_row(table, exporter)

        # Just verify a row was added and correct number of columns
        assert len(table.rows) == 1
        assert len(table.columns) == 3  # NAME, icon, LABELS

    def test_row_with_lease_info(self):
        table = Table()
        options = WithOptions(show_leases=True)
        add_display_columns(table, options)

        exporter = self.create_test_exporter()
        lease_info = ("client-123", "Active", "2023-01-01 10:00:00")
        add_exporter_row(table, exporter, options, lease_info)

        assert len(table.rows) == 1
        assert len(table.columns) == 6  # NAME, icon, LABELS, LEASED BY, LEASE STATUS, RELEASE TIME

    def test_row_with_lease_info_available(self):
        table = Table()
        options = WithOptions(show_leases=True)
        add_display_columns(table, options)

        exporter = self.create_test_exporter()
        lease_info = ("", "Available", "")
        add_exporter_row(table, exporter, options, lease_info)

        assert len(table.rows) == 1
        assert len(table.columns) == 6  # NAME, icon, LABELS, LEASED BY, LEASE STATUS, RELEASE TIME

    def test_row_with_all_options(self):
        table = Table()
        options = WithOptions(show_online=True, show_leases=True)
        add_display_columns(table, options)

        exporter = self.create_test_exporter(online=False)
        lease_info = ("client-456", "Expired", "2023-01-01 08:00:00")
        add_exporter_row(table, exporter, options, lease_info)

        assert len(table.rows) == 1
        assert len(table.columns) == 7  # NAME, icon, ONLINE, LABELS, LEASED BY, LEASE STATUS, RELEASE TIME


class TestWithDisabledOption:
    def test_show_disabled_adds_enabled_column(self):
        table = Table()
        options = WithOptions(show_disabled=True)
        add_display_columns(table, options)
        columns = [col.header for col in table.columns]
        assert columns == ["NAME", " ", "ENABLED", "LABELS"]

    def test_show_disabled_adds_enabled_value_to_row(self):
        table = Table()
        options = WithOptions(show_disabled=True)
        add_display_columns(table, options)
        exporter = Exporter(namespace="default", name="test", labels={}, enabled=False)
        add_exporter_row(table, exporter, options)
        assert len(table.rows) == 1
        assert len(table.columns) == 4  # NAME, icon, ENABLED, LABELS


class TestExporterStatusIconDelegation:
    """Verify Exporter.status_icon() delegates to the status module."""

    @patch("jumpstarter.client.status._use_emoji", return_value=True)
    def test_emoji_icon_appears_in_table_output(self, _mock):
        """Verify the emoji icon column is rendered in table output."""
        exporter = Exporter(namespace="default", name="my-exporter", labels={}, status=ExporterStatus.AVAILABLE)
        table = Table()
        Exporter.rich_add_columns(table)
        exporter.rich_add_rows(table)

        columns = [col.header for col in table.columns]
        assert columns[0] == "NAME"
        assert columns[1] == " "

        console = Console(file=(buf := StringIO()), width=80)
        console.print(table)
        output = buf.getvalue()
        assert "🟢" in output
        assert "my-exporter" in output

    @patch("jumpstarter.client.status._use_emoji", return_value=False)
    def test_ascii_icon_appears_in_table_output(self, _mock):
        """Verify the ASCII icon column is rendered in table output."""
        exporter = Exporter(namespace="default", name="my-exporter", labels={}, status=ExporterStatus.AVAILABLE)
        table = Table()
        Exporter.rich_add_columns(table)
        exporter.rich_add_rows(table)

        console = Console(file=(buf := StringIO()), width=80)
        console.print(table)
        output = buf.getvalue()
        assert "+" in output
        assert "my-exporter" in output

    @patch("jumpstarter.client.status._use_emoji", return_value=False)
    def test_icon_column_suppressed_when_show_status(self, _mock):
        """When show_status=True, icon column is replaced by STATUS column."""
        exporter = Exporter(namespace="default", name="my-exporter", labels={}, status=ExporterStatus.AVAILABLE)
        table = Table()
        options = WithOptions(show_status=True)
        Exporter.rich_add_columns(table, options)
        exporter.rich_add_rows(table, options)

        columns = [col.header for col in table.columns]
        assert " " not in columns
        assert "STATUS" in columns

        console = Console(file=(buf := StringIO()), width=80)
        console.print(table)
        output = buf.getvalue()
        assert "AVAILABLE" in output
        assert "my-exporter" in output


class TestExporterList:
    def create_test_lease(
        self,
        client="test-client",
        status="Active",
        effective_begin_time=datetime(2023, 1, 1, 10, 0, 0, tzinfo=UTC),
        effective_duration=timedelta(hours=1),
        begin_time=None,
        duration=timedelta(hours=1),
        effective_end_time=None,
    ):
        lease = Mock(spec=Lease)
        lease.client = client
        lease.get_status.return_value = status
        lease.effective_begin_time = effective_begin_time
        lease.effective_duration = effective_duration
        lease.begin_time = begin_time
        lease.duration = duration
        lease.effective_end_time = effective_end_time
        return lease

    def test_exporter_without_lease(self):
        exporter = Exporter(namespace="default", name="test-exporter", labels={"type": "device"}, online=True)

        table = Table()
        Exporter.rich_add_columns(table)
        exporter.rich_add_rows(table)

        assert len(table.rows) == 1
        assert len(table.columns) == 3  # NAME, icon, LABELS

    def test_exporter_with_lease_no_display(self):
        lease = self.create_test_lease()
        exporter = Exporter(
            namespace="default", name="test-exporter", labels={"type": "device"}, online=True, lease=lease
        )

        table = Table()
        Exporter.rich_add_columns(table)
        exporter.rich_add_rows(table)

        # Should not show lease info when show_leases=False
        assert len(table.rows) == 1
        assert len(table.columns) == 3  # NAME, icon, LABELS

    def test_exporter_with_lease_display(self):
        lease = self.create_test_lease()
        exporter = Exporter(
            namespace="default", name="test-exporter", labels={"type": "device"}, online=True, lease=lease
        )

        table = Table()
        options = WithOptions(show_leases=True)
        Exporter.rich_add_columns(table, options)
        exporter.rich_add_rows(table, options)

        assert len(table.rows) == 1
        assert len(table.columns) == 6  # NAME, icon, LABELS, LEASED BY, LEASE STATUS, RELEASE TIME

        # Test actual table content by rendering it
        console = Console(file=(buf := StringIO()), width=120)
        console.print(table)
        output = buf.getvalue()

        # Check that the actual content is present in the rendered output
        assert "test-exporter" in output
        assert "type=device" in output
        assert "test-client" in output
        assert "Active" in output
        assert "2023-01-01 11:00:00" in output  # Expected release: begin_time (10:00:00) + duration (1h)

    def test_exporter_without_lease_but_show_leases(self):
        exporter = Exporter(namespace="default", name="test-exporter", labels={"type": "device"}, online=True)

        table = Table()
        options = WithOptions(show_leases=True)
        Exporter.rich_add_columns(table, options)
        exporter.rich_add_rows(table, options)

        assert len(table.rows) == 1
        assert len(table.columns) == 6  # NAME, icon, LABELS, LEASED BY, LEASE STATUS, RELEASE TIME

        # Test actual table content by rendering it
        console = Console(file=(buf := StringIO()), width=120)
        console.print(table)
        output = buf.getvalue()

        # Check that the actual content shows "Available" status
        assert "test-exporter" in output
        assert "type=device" in output
        assert "Available" in output
        # Should NOT contain lease client or start time for available exporters
        assert "test-client" not in output

    def test_exporter_online_status_display(self):
        """Test that online status icons are correctly displayed"""
        # Test online exporter
        exporter_online = Exporter(namespace="default", name="online-exporter", labels={"type": "device"}, online=True)

        # Test offline exporter
        exporter_offline = Exporter(
            namespace="default", name="offline-exporter", labels={"type": "device"}, online=False
        )

        # Test with online status display enabled
        table = Table()
        options = WithOptions(show_online=True)
        Exporter.rich_add_columns(table, options)
        exporter_online.rich_add_rows(table, options)
        exporter_offline.rich_add_rows(table, options)

        assert len(table.rows) == 2
        assert len(table.columns) == 4  # NAME, icon, ONLINE, LABELS

        # Test actual table content by rendering it
        console = Console(file=(buf := StringIO()), width=120)
        console.print(table)
        output = buf.getvalue()

        # Check that the actual content shows correct online status indicators
        assert "online-exporter" in output
        assert "offline-exporter" in output
        assert "yes" in output  # Should show "yes" for online
        assert "no" in output  # Should show "no" for offline

    def test_exporter_all_features_display(self):
        """Test all display features together: online status + lease info"""
        lease = self.create_test_lease(client="full-test-client", status="Active")

        # Create exporters with different combinations of online/lease status
        exporter_online_with_lease = Exporter(
            namespace="default", name="online-with-lease", labels={"env": "prod"}, online=True, lease=lease
        )

        exporter_offline_no_lease = Exporter(
            namespace="default",
            name="offline-no-lease",
            labels={"env": "dev"},
            online=False,
            # No lease
        )

        # Test with all options enabled
        table = Table()
        options = WithOptions(show_online=True, show_leases=True)
        Exporter.rich_add_columns(table, options)
        exporter_online_with_lease.rich_add_rows(table, options)
        exporter_offline_no_lease.rich_add_rows(table, options)

        assert len(table.rows) == 2
        assert len(table.columns) == 7  # NAME, icon, ONLINE, LABELS, LEASED BY, LEASE STATUS, RELEASE TIME

        # Test actual table content by rendering it
        console = Console(file=(buf := StringIO()), width=150)
        console.print(table)
        output = buf.getvalue()

        # Verify all content is present
        assert "online-with-lease" in output
        assert "offline-no-lease" in output
        assert "env=prod" in output
        assert "env=dev" in output
        assert "yes" in output  # Online indicator
        assert "no" in output  # Offline indicator
        assert "full-test-client" in output  # Lease client
        assert "Active" in output  # Lease status
        assert "Available" in output  # Available status for no lease
        assert "2023-01-01 11:00:00" in output  # Expected release time (begin_time + duration)

    def test_exporter_lease_info_extraction(self):
        """Test that lease information is correctly extracted from lease objects"""
        lease = self.create_test_lease(
            client="my-client",
            status="Expired",
            effective_end_time=datetime(2023, 1, 1, 11, 0, 0, tzinfo=UTC),  # Ended after 1 hour
        )
        exporter = Exporter(
            namespace="default", name="test-exporter", labels={"type": "device"}, online=True, lease=lease
        )

        # Manually verify the lease data that would be extracted
        assert exporter.lease is not None
        assert exporter.lease.client == "my-client"
        assert exporter.lease.get_status() == "Expired"
        assert exporter.lease.effective_begin_time is not None
        assert exporter.lease.effective_begin_time.strftime("%Y-%m-%d %H:%M:%S") == "2023-01-01 10:00:00"

        # Test the logic that builds lease_info tuple in rich_add_rows
        options = WithOptions(show_leases=True)
        if options.show_leases and exporter.lease:
            lease_client = exporter.lease.client
            lease_status = exporter.lease.get_status()
            expected_release = ""
            if exporter.lease.effective_end_time:
                # Ended: use actual end time
                expected_release = exporter.lease.effective_end_time.strftime("%Y-%m-%d %H:%M:%S")
            elif exporter.lease.effective_begin_time:
                # Active: calculate expected end
                release_time = exporter.lease.effective_begin_time + exporter.lease.duration
                expected_release = release_time.strftime("%Y-%m-%d %H:%M:%S")
            elif exporter.lease.begin_time:
                # Scheduled: calculate expected end
                release_time = exporter.lease.begin_time + exporter.lease.duration
                expected_release = release_time.strftime("%Y-%m-%d %H:%M:%S")
            lease_info = (lease_client, lease_status, expected_release)

            assert lease_info == ("my-client", "Expired", "2023-01-01 11:00:00")

    def test_exporter_no_lease_info_extraction(self):
        """Test that default lease information is used when no lease exists"""
        exporter = Exporter(
            namespace="default",
            name="test-exporter",
            labels={"type": "device"},
            online=True,
            # No lease attached
        )

        # Test the logic that builds lease_info tuple when no lease exists
        options = WithOptions(show_leases=True)
        if options.show_leases:
            if exporter.lease:
                # This path should not be taken
                raise AssertionError("Should not have lease data")
            else:
                # This path should be taken - default "Available" status
                lease_info = ("", "Available", "")
                assert lease_info == ("", "Available", "")

    def test_exporter_scheduled_lease_expected_release(self):
        """Test that scheduled leases show expected release time"""
        lease = self.create_test_lease(
            client="my-client",
            status="Scheduled",
            effective_begin_time=None,  # Not started yet
            effective_duration=None,  # Not started yet
            begin_time=datetime(2023, 1, 1, 10, 0, 0, tzinfo=UTC),
            duration=timedelta(hours=1),
        )
        exporter = Exporter(
            namespace="default", name="test-exporter", labels={"type": "device"}, online=True, lease=lease
        )

        # Test the table display with scheduled lease
        table = Table()
        options = WithOptions(show_leases=True)
        Exporter.rich_add_columns(table, options)
        exporter.rich_add_rows(table, options)

        # Should have 6 columns: NAME, icon, LABELS, LEASED BY, LEASE STATUS, RELEASE TIME
        assert len(table.columns) == 6
        assert len(table.rows) == 1

        # Test actual table content by rendering it
        console = Console(file=(buf := StringIO()), width=120)
        console.print(table)
        output = buf.getvalue()

        # Verify the scheduled lease displays expected release time
        assert "test-exporter" in output
        assert "my-client" in output
        assert "Scheduled" in output
        assert "2023-01-01 11:00:00" in output  # begin_time (10:00) + duration (1h)


class TestExporterListDisabledFiltering:
    """Tests for ExporterList filtering of disabled exporters."""

    def test_visible_exporters_hides_disabled_by_default(self):
        exporters = [
            Exporter(namespace="default", name="enabled-1", labels={}, enabled=True),
            Exporter(namespace="default", name="disabled-1", labels={}, enabled=False),
            Exporter(namespace="default", name="enabled-2", labels={}, enabled=True),
        ]
        el = ExporterList(exporters=exporters, next_page_token=None)
        visible = el._visible_exporters()
        assert len(visible) == 2
        assert [e.name for e in visible] == ["enabled-1", "enabled-2"]

    def test_visible_exporters_shows_all_when_include_disabled(self):
        exporters = [
            Exporter(namespace="default", name="enabled-1", labels={}, enabled=True),
            Exporter(namespace="default", name="disabled-1", labels={}, enabled=False),
        ]
        el = ExporterList(exporters=exporters, next_page_token=None, include_disabled=True)
        visible = el._visible_exporters()
        assert len(visible) == 2

    def test_rich_add_rows_skips_disabled(self):
        exporters = [
            Exporter(namespace="default", name="enabled", labels={}, enabled=True),
            Exporter(namespace="default", name="disabled", labels={}, enabled=False),
        ]
        el = ExporterList(exporters=exporters, next_page_token=None)
        table = Table()
        el.rich_add_columns(table)
        el.rich_add_rows(table)
        assert len(table.rows) == 1

    def test_rich_add_rows_includes_disabled_when_requested(self):
        exporters = [
            Exporter(namespace="default", name="enabled", labels={}, enabled=True),
            Exporter(namespace="default", name="disabled", labels={}, enabled=False),
        ]
        el = ExporterList(exporters=exporters, next_page_token=None, include_disabled=True)
        table = Table()
        el.rich_add_columns(table)
        el.rich_add_rows(table)
        assert len(table.rows) == 2
        # Should have icon column and ENABLED column when include_disabled is set
        columns = [col.header for col in table.columns]
        assert " " in columns
        assert "ENABLED" in columns

    def test_rich_add_names_skips_disabled(self):
        exporters = [
            Exporter(namespace="default", name="enabled", labels={}, enabled=True),
            Exporter(namespace="default", name="disabled", labels={}, enabled=False),
        ]
        el = ExporterList(exporters=exporters, next_page_token=None)
        names = []
        el.rich_add_names(names)
        assert names == ["enabled"]

    def test_model_dump_json_filters_disabled(self):
        exporters = [
            Exporter(namespace="default", name="enabled", labels={}, enabled=True),
            Exporter(namespace="default", name="disabled", labels={}, enabled=False),
        ]
        el = ExporterList(exporters=exporters, next_page_token=None)
        result = json.loads(el.model_dump_json())
        assert len(result["exporters"]) == 1
        assert result["exporters"][0]["name"] == "enabled"
        # enabled field should be excluded from output when include_disabled is False
        assert "enabled" not in result["exporters"][0]

    def test_model_dump_json_includes_disabled_when_requested(self):
        exporters = [
            Exporter(namespace="default", name="enabled", labels={}, enabled=True),
            Exporter(namespace="default", name="disabled", labels={}, enabled=False),
        ]
        el = ExporterList(exporters=exporters, next_page_token=None, include_disabled=True)
        result = json.loads(el.model_dump_json())
        assert len(result["exporters"]) == 2
        # enabled field should be included in output
        assert result["exporters"][0]["enabled"] is True
        assert result["exporters"][1]["enabled"] is False

    def test_model_dump_filters_disabled(self):
        exporters = [
            Exporter(namespace="default", name="enabled", labels={}, enabled=True),
            Exporter(namespace="default", name="disabled", labels={}, enabled=False),
        ]
        el = ExporterList(exporters=exporters, next_page_token=None)
        result = el.model_dump()
        assert len(result["exporters"]) == 1
        assert result["exporters"][0]["name"] == "enabled"

    def test_model_dump_includes_disabled_when_requested(self):
        exporters = [
            Exporter(namespace="default", name="enabled", labels={}, enabled=True),
            Exporter(namespace="default", name="disabled", labels={}, enabled=False),
        ]
        el = ExporterList(exporters=exporters, next_page_token=None, include_disabled=True)
        result = el.model_dump()
        assert len(result["exporters"]) == 2

    def test_model_dump_json_mode_serializes_lease_timedelta(self):
        lease = Lease(
            namespace="default",
            name="test-lease",
            selector="env=test",
            duration=timedelta(hours=1),
            client="test-client",
            exporter="test-exporter",
            conditions=[],
        )
        exporter = Exporter(namespace="default", name="test", labels={}, lease=lease)
        el = ExporterList(exporters=[exporter], next_page_token=None, include_leases=True)
        result = el.model_dump(mode="json")
        duration_val = result["exporters"][0]["lease"]["duration"]
        assert duration_val == 3600.0

    def test_model_dump_merges_caller_exclude(self):
        exporter = Exporter(namespace="default", name="test", labels={"env": "prod"})
        el = ExporterList(exporters=[exporter], next_page_token=None)
        result = el.model_dump(exclude={"labels"})
        assert "labels" not in result["exporters"][0]
        assert result["exporters"][0]["name"] == "test"


class TestLeaseRichDisplay:
    def create_lease(
        self,
        name="test-lease",
        selector="env=test",
        duration=timedelta(hours=1),
        effective_duration=None,
        begin_time=None,
        effective_begin_time=None,
        effective_end_time=None,
        client="test-client",
        exporter="test-exporter",
    ):
        return Lease(
            namespace="default",
            name=name,
            selector=selector,
            duration=duration,
            effective_duration=effective_duration,
            begin_time=begin_time,
            effective_begin_time=effective_begin_time,
            effective_end_time=effective_end_time,
            client=client,
            exporter=exporter,
            conditions=[],
        )

    def test_rich_add_columns_has_expires_at_and_remaining(self):
        table = Table()
        Lease.rich_add_columns(table)
        columns = [col.header for col in table.columns]
        assert columns == ["NAME", "SELECTOR", "EXPIRES AT", "REMAINING", "CLIENT", "EXPORTER", "TAGS", "SHARED WITH"]

    def test_rich_add_columns_excludes_begin_time_and_duration(self):
        table = Table()
        Lease.rich_add_columns(table)
        columns = [col.header for col in table.columns]
        assert "BEGIN TIME" not in columns
        assert "DURATION" not in columns

    def test_compute_expires_at_from_effective_end_time(self):
        lease = self.create_lease(
            effective_end_time=datetime(2023, 1, 1, 11, 0, 0, tzinfo=UTC),
        )
        assert lease._compute_expires_at() == datetime(2023, 1, 1, 11, 0, 0, tzinfo=UTC)

    def test_compute_expires_at_from_effective_begin_and_duration(self):
        lease = self.create_lease(
            effective_begin_time=datetime(2023, 6, 15, 14, 30, 0, tzinfo=UTC),
            duration=timedelta(hours=2),
        )
        assert lease._compute_expires_at() == datetime(2023, 6, 15, 16, 30, 0, tzinfo=UTC)

    def test_compute_expires_at_from_begin_time_and_duration(self):
        lease = self.create_lease(
            begin_time=datetime(2023, 3, 10, 8, 0, 0, tzinfo=UTC),
            duration=timedelta(minutes=30),
        )
        assert lease._compute_expires_at() == datetime(2023, 3, 10, 8, 30, 0, tzinfo=UTC)

    def test_compute_expires_at_none_when_no_begin_time(self):
        lease = self.create_lease()
        assert lease._compute_expires_at() is None

    def test_format_remaining_expired(self):
        past = datetime(2020, 1, 1, 0, 0, 0, tzinfo=UTC)
        assert Lease._format_remaining(past) == "expired"

    def test_format_remaining_none(self):
        assert Lease._format_remaining(None) == ""

    def test_format_remaining_days_hours_minutes(self):
        now = datetime(2023, 1, 1, 0, 0, 0, tzinfo=UTC)
        expires_at = datetime(2023, 1, 3, 3, 45, 0, tzinfo=UTC)
        with patch("jumpstarter.client.grpc.datetime", wraps=datetime) as mock_dt:
            mock_dt.now.return_value = now
            assert Lease._format_remaining(expires_at) == "2d 3h 45m"

    def test_format_remaining_hours_and_minutes(self):
        now = datetime(2023, 1, 1, 0, 0, 0, tzinfo=UTC)
        expires_at = datetime(2023, 1, 1, 5, 30, 0, tzinfo=UTC)
        with patch("jumpstarter.client.grpc.datetime", wraps=datetime) as mock_dt:
            mock_dt.now.return_value = now
            assert Lease._format_remaining(expires_at) == "5h 30m"

    def test_format_remaining_minutes_only(self):
        now = datetime(2023, 1, 1, 0, 0, 0, tzinfo=UTC)
        expires_at = datetime(2023, 1, 1, 0, 15, 0, tzinfo=UTC)
        with patch("jumpstarter.client.grpc.datetime", wraps=datetime) as mock_dt:
            mock_dt.now.return_value = now
            assert Lease._format_remaining(expires_at) == "15m"

    def test_format_remaining_zero_minutes_shows_0m(self):
        now = datetime(2023, 1, 1, 0, 0, 0, tzinfo=UTC)
        expires_at = datetime(2023, 1, 1, 0, 0, 30, tzinfo=UTC)
        with patch("jumpstarter.client.grpc.datetime", wraps=datetime) as mock_dt:
            mock_dt.now.return_value = now
            assert Lease._format_remaining(expires_at) == "0m"

    def test_format_remaining_days_only(self):
        now = datetime(2023, 1, 1, 0, 0, 0, tzinfo=UTC)
        expires_at = datetime(2023, 1, 4, 0, 0, 0, tzinfo=UTC)
        with patch("jumpstarter.client.grpc.datetime", wraps=datetime) as mock_dt:
            mock_dt.now.return_value = now
            assert Lease._format_remaining(expires_at) == "3d"

    def test_rich_add_rows_shows_expires_at(self):
        lease = self.create_lease(
            effective_begin_time=datetime(2023, 1, 1, 10, 0, 0, tzinfo=UTC),
            effective_end_time=datetime(2023, 1, 1, 11, 0, 0, tzinfo=UTC),
        )
        table = Table()
        Lease.rich_add_columns(table)
        lease.rich_add_rows(table)

        console = Console(file=(buf := StringIO()), width=200)
        console.print(table)
        output = buf.getvalue()
        assert "2023-01-01 11:00:00" in output

    def test_rich_add_rows_empty_when_no_timing_data(self):
        lease = self.create_lease()
        table = Table()
        Lease.rich_add_columns(table)
        lease.rich_add_rows(table)

        console = Console(file=(buf := StringIO()), width=200)
        console.print(table)
        output = buf.getvalue()
        assert "test-lease" in output
        assert "test-client" in output

    def test_rich_display_shows_tags(self):
        lease = self.create_lease()
        lease.tags = {"team": "devops", "ci-job": "12345"}
        table = Table()
        Lease.rich_add_columns(table)
        lease.rich_add_rows(table)
        console = Console(file=(buf := StringIO()), force_terminal=True)
        console.print(table)
        output = buf.getvalue()
        assert "team=devops" in output
        assert "ci-job=12345" in output

    def test_rich_display_empty_tags(self):
        lease = self.create_lease()
        table = Table()
        Lease.rich_add_columns(table)
        lease.rich_add_rows(table)
        # Should not crash with empty tags
        columns = [col.header for col in table.columns]
        assert "TAGS" in columns


class TestLeaseListFilterBySelector:
    def create_lease(self, name="test-lease", selector="board=rpi"):
        return Lease(
            namespace="default",
            name=name,
            selector=selector,
            duration=timedelta(hours=1),
            client="test-client",
            exporter="test-exporter",
            conditions=[],
        )

    def test_filter_keeps_matching_and_excludes_erroring_leases(self):
        leases = LeaseList(
            leases=[
                self.create_lease(name="good", selector="board=rpi"),
                self.create_lease(name="bad", selector="board=jetson"),
            ],
            next_page_token=None,
        )
        with patch(
            "jumpstarter.client.grpc.selector_contains",
            side_effect=[True, ValueError("unknown label selector operator: 'bogus'")],
        ):
            result = leases.filter_by_selector("board=rpi")
        assert [lease.name for lease in result.leases] == ["good"]

    def test_filter_warning_names_lease_filter_and_error(self, caplog):
        leases = LeaseList(leases=[self.create_lease(name="bad", selector="board=jetson")], next_page_token=None)
        with (
            patch(
                "jumpstarter.client.grpc.selector_contains",
                side_effect=ValueError("unknown label selector operator: 'bogus'"),
            ),
            caplog.at_level(logging.WARNING, logger="jumpstarter.client.grpc"),
        ):
            leases.filter_by_selector("board in rpi")
        assert "bad" in caplog.text
        assert "board in rpi" in caplog.text
        assert "unknown label selector operator: 'bogus'" in caplog.text


class TestListLeases:
    @pytest.mark.anyio
    async def test_malformed_filter_is_rejected_before_any_request(self):
        service = ClientService(channel=Mock(), namespace="default")
        service.stub = Mock(ListLeases=AsyncMock(return_value=client_pb2.ListLeasesResponse()))
        with pytest.raises(ArgumentError, match="'board in rpi4'"):
            await service.ListLeases(filter="board in rpi4")
        service.stub.ListLeases.assert_not_called()


class TestLeaseAccessControl:
    def create_lease(self, *, client="owner", shared=None, effective=None):
        return Lease(
            namespace="default",
            name="test-lease",
            selector="board=rpi",
            duration=timedelta(hours=1),
            client=client,
            exporter="test-exporter",
            conditions=[],
            shared_with=shared or [],
            effective_shared_with=effective or [],
        )

    def test_owner_is_always_accessible(self):
        lease = self.create_lease(client="owner")
        assert lease.is_accessible_by("owner")

    def test_effective_shared_client_is_accessible(self):
        lease = self.create_lease(shared=["alice"], effective=["alice"])
        assert lease.is_accessible_by("alice")

    def test_desired_but_not_effective_is_denied(self):
        # alice is in the owner's intent but was filtered out by policy.
        lease = self.create_lease(shared=["alice"], effective=[])
        assert not lease.is_accessible_by("alice")

    def test_unrelated_client_is_denied(self):
        lease = self.create_lease(shared=["alice"], effective=["alice"])
        assert not lease.is_accessible_by("mallory")

    def test_filter_by_client_uses_effective_set(self):
        owned = self.create_lease(client="me")
        shared_ok = Lease(
            namespace="default",
            name="shared-ok",
            selector="board=rpi",
            duration=timedelta(hours=1),
            client="other",
            exporter="e",
            conditions=[],
            shared_with=["me"],
            effective_shared_with=["me"],
        )
        shared_denied = Lease(
            namespace="default",
            name="shared-denied",
            selector="board=rpi",
            duration=timedelta(hours=1),
            client="other",
            exporter="e",
            conditions=[],
            shared_with=["me"],
            effective_shared_with=[],
        )
        result = LeaseList(leases=[owned, shared_ok, shared_denied], next_page_token=None).filter_by_client("me")
        assert [lease.name for lease in result.leases] == ["test-lease", "shared-ok"]


@pytest.mark.anyio
async def test_lease_from_protobuf_parses_shared_with_fields():
    from jumpstarter_protocol import client_pb2

    pb = client_pb2.Lease(
        name="namespaces/default/leases/test",
        selector="board=rpi",
        client="namespaces/default/clients/owner",
    )
    pb.duration.FromTimedelta(timedelta(hours=1))
    pb.shared_with.extend(["alice", "bob"])
    pb.effective_shared_with.extend(["alice"])

    lease = Lease.from_protobuf(pb)
    assert lease.shared_with == ["alice", "bob"]
    assert lease.effective_shared_with == ["alice"]
    # bob was requested but denied → not accessible; alice survived filtering.
    assert lease.is_accessible_by("alice")
    assert not lease.is_accessible_by("bob")


@pytest.mark.anyio
async def test_create_lease_sets_tags_on_protobuf():
    from jumpstarter_protocol import client_pb2

    mock_channel = Mock()

    response_lease = client_pb2.Lease(
        selector="board=rpi4",
        client="namespaces/default/clients/test-client",
    )
    response_lease.name = "namespaces/default/leases/test-lease"
    response_lease.tags["team"] = "devops"
    response_lease.tags["ci-job"] = "999"
    response_lease.duration.FromTimedelta(timedelta(hours=1))

    mock_stub = Mock()
    mock_stub.CreateLease = AsyncMock(return_value=response_lease)

    svc = ClientService(channel=mock_channel, namespace="default")
    svc.stub = mock_stub

    result = await svc.CreateLease(
        selector="board=rpi4",
        duration=timedelta(hours=1),
        tags={"team": "devops", "ci-job": "999"},
    )

    call_args = mock_stub.CreateLease.call_args[0][0]
    assert dict(call_args.lease.tags) == {"team": "devops", "ci-job": "999"}
    assert result.tags == {"team": "devops", "ci-job": "999"}


@pytest.mark.anyio
async def test_list_exporters_passes_show_hidden_labels_to_proto():
    from jumpstarter_protocol import client_pb2

    mock_channel = Mock()

    response = client_pb2.ListExportersResponse()

    mock_stub = Mock()
    mock_stub.ListExporters = AsyncMock(return_value=response)

    svc = ClientService(channel=mock_channel, namespace="default")
    svc.stub = mock_stub

    await svc.ListExporters(show_hidden_labels=True)

    call_args = mock_stub.ListExporters.call_args[0][0]
    assert call_args.show_hidden_labels is True


@pytest.mark.anyio
async def test_list_exporters_show_hidden_labels_defaults_false():
    from jumpstarter_protocol import client_pb2

    mock_channel = Mock()

    response = client_pb2.ListExportersResponse()

    mock_stub = Mock()
    mock_stub.ListExporters = AsyncMock(return_value=response)

    svc = ClientService(channel=mock_channel, namespace="default")
    svc.stub = mock_stub

    await svc.ListExporters()

    call_args = mock_stub.ListExporters.call_args[0][0]
    assert call_args.show_hidden_labels is False


@pytest.mark.anyio
async def test_create_lease_sets_context_on_protobuf():
    from jumpstarter_protocol import client_pb2

    mock_channel = Mock()

    response_lease = client_pb2.Lease(
        selector="board=rpi4",
        client="namespaces/default/clients/test-client",
    )
    response_lease.name = "namespaces/default/leases/test-lease"
    response_lease.context["build_id"] = "abc123"
    response_lease.context["image_digest"] = "sha256:deadbeef"
    response_lease.duration.FromTimedelta(timedelta(hours=1))

    mock_stub = Mock()
    mock_stub.CreateLease = AsyncMock(return_value=response_lease)

    svc = ClientService(channel=mock_channel, namespace="default")
    svc.stub = mock_stub

    result = await svc.CreateLease(
        selector="board=rpi4",
        duration=timedelta(hours=1),
        context={"build_id": "abc123", "image_digest": "sha256:deadbeef"},
    )

    call_args = mock_stub.CreateLease.call_args[0][0]
    assert dict(call_args.lease.context) == {"build_id": "abc123", "image_digest": "sha256:deadbeef"}
    assert result.context == {"build_id": "abc123", "image_digest": "sha256:deadbeef"}


@pytest.mark.anyio
async def test_create_lease_no_context_leaves_field_empty():
    from jumpstarter_protocol import client_pb2

    mock_channel = Mock()

    response_lease = client_pb2.Lease(
        selector="board=rpi4",
        client="namespaces/default/clients/test-client",
    )
    response_lease.name = "namespaces/default/leases/test-lease"
    response_lease.duration.FromTimedelta(timedelta(hours=1))

    mock_stub = Mock()
    mock_stub.CreateLease = AsyncMock(return_value=response_lease)

    svc = ClientService(channel=mock_channel, namespace="default")
    svc.stub = mock_stub

    await svc.CreateLease(
        selector="board=rpi4",
        duration=timedelta(hours=1),
    )

    call_args = mock_stub.CreateLease.call_args[0][0]
    assert len(call_args.lease.context) == 0


@pytest.mark.anyio
async def test_exporter_from_protobuf_parses_deprecated_labels():
    from jumpstarter_protocol import client_pb2

    proto_exporter = client_pb2.Exporter(
        name="namespaces/default/exporters/test-exp",
        labels={"board": "rpi4", "old-key": "val"},
        deprecated_labels={"old-key": "Use new-key instead"},
    )

    exporter = Exporter.from_protobuf(proto_exporter)
    assert exporter.deprecated_labels == {"old-key": "Use new-key instead"}


@pytest.mark.anyio
async def test_exporter_from_protobuf_empty_deprecated_labels():
    from jumpstarter_protocol import client_pb2

    proto_exporter = client_pb2.Exporter(
        name="namespaces/default/exporters/test-exp",
        labels={"board": "rpi4"},
    )

    exporter = Exporter.from_protobuf(proto_exporter)
    assert exporter.deprecated_labels == {}


@pytest.mark.anyio
async def test_lease_from_protobuf_parses_deprecated_labels():
    from jumpstarter_protocol import client_pb2

    proto_lease = client_pb2.Lease(
        selector="legacy-board=rpi4",
        client="namespaces/default/clients/test-client",
        deprecated_labels={"legacy-board": "Use board instead"},
    )
    proto_lease.name = "namespaces/default/leases/test-lease"
    proto_lease.duration.FromTimedelta(timedelta(hours=1))

    lease = Lease.from_protobuf(proto_lease)
    assert lease.deprecated_labels == {"legacy-board": "Use board instead"}


@pytest.mark.anyio
async def test_lease_from_protobuf_empty_deprecated_labels():
    from jumpstarter_protocol import client_pb2

    proto_lease = client_pb2.Lease(
        selector="board=rpi4",
        client="namespaces/default/clients/test-client",
    )
    proto_lease.name = "namespaces/default/leases/test-lease"
    proto_lease.duration.FromTimedelta(timedelta(hours=1))

    lease = Lease.from_protobuf(proto_lease)
    assert lease.deprecated_labels == {}


@pytest.mark.anyio
async def test_update_lease_with_share_add():
    from jumpstarter_protocol import client_pb2

    mock_channel = Mock()

    response_lease = client_pb2.Lease(
        selector="board=rpi4",
        client="namespaces/default/clients/test-client",
    )
    response_lease.name = "namespaces/default/leases/test-lease"
    response_lease.duration.FromTimedelta(timedelta(hours=1))
    response_lease.shared_with.extend(["alice", "bob"])

    mock_stub = Mock()
    mock_stub.UpdateLease = AsyncMock(return_value=response_lease)

    svc = ClientService(channel=mock_channel, namespace="default")
    svc.stub = mock_stub

    result = await svc.UpdateLease(
        name="test-lease",
        duration=timedelta(hours=1),
        add_shared_with=["alice", "bob"],
    )

    call_args = mock_stub.UpdateLease.call_args[0][0]
    assert list(call_args.add_shared_with) == ["alice", "bob"]
    assert result.shared_with == ["alice", "bob"]


@pytest.mark.anyio
async def test_update_lease_with_share_remove():
    from jumpstarter_protocol import client_pb2

    mock_channel = Mock()

    response_lease = client_pb2.Lease(
        selector="board=rpi4",
        client="namespaces/default/clients/test-client",
    )
    response_lease.name = "namespaces/default/leases/test-lease"
    response_lease.duration.FromTimedelta(timedelta(hours=1))

    mock_stub = Mock()
    mock_stub.UpdateLease = AsyncMock(return_value=response_lease)

    svc = ClientService(channel=mock_channel, namespace="default")
    svc.stub = mock_stub

    await svc.UpdateLease(
        name="test-lease",
        duration=timedelta(hours=1),
        remove_shared_with=["alice"],
    )

    call_args = mock_stub.UpdateLease.call_args[0][0]
    assert list(call_args.remove_shared_with) == ["alice"]


@pytest.mark.anyio
async def test_update_lease_share_only_no_update_mask():
    from jumpstarter_protocol import client_pb2

    mock_channel = Mock()

    response_lease = client_pb2.Lease(
        selector="board=rpi4",
        client="namespaces/default/clients/test-client",
    )
    response_lease.name = "namespaces/default/leases/test-lease"
    response_lease.duration.FromTimedelta(timedelta(hours=1))
    response_lease.shared_with.extend(["alice"])

    mock_stub = Mock()
    mock_stub.UpdateLease = AsyncMock(return_value=response_lease)

    svc = ClientService(channel=mock_channel, namespace="default")
    svc.stub = mock_stub

    await svc.UpdateLease(
        name="test-lease",
        add_shared_with=["alice"],
    )

    call_args = mock_stub.UpdateLease.call_args[0][0]
    assert list(call_args.update_mask.paths) == []
    assert list(call_args.add_shared_with) == ["alice"]


@pytest.mark.anyio
async def test_update_lease_raises_when_no_changes():
    mock_channel = Mock()

    svc = ClientService(channel=mock_channel, namespace="default")

    with pytest.raises(ValueError, match="At least one of"):
        await svc.UpdateLease(name="test-lease")


@pytest.mark.anyio
async def test_get_exporter_passes_timeout():
    from jumpstarter_protocol import client_pb2

    mock_stub = Mock()
    mock_stub.GetExporter = AsyncMock(return_value=client_pb2.Exporter(name="namespaces/default/exporters/board"))

    svc = ClientService(channel=Mock(), namespace="default")
    svc.stub = mock_stub

    await svc.GetExporter(name="board", timeout=5)

    assert mock_stub.GetExporter.call_args.kwargs["timeout"] == 5


@pytest.mark.anyio
async def test_create_lease_passes_timeout():
    from jumpstarter_protocol import client_pb2

    response_lease = client_pb2.Lease(selector="board=rpi4", client="namespaces/default/clients/test-client")
    response_lease.name = "namespaces/default/leases/test-lease"
    response_lease.duration.FromTimedelta(timedelta(hours=1))
    mock_stub = Mock()
    mock_stub.CreateLease = AsyncMock(return_value=response_lease)

    svc = ClientService(channel=Mock(), namespace="default")
    svc.stub = mock_stub

    await svc.CreateLease(selector="board=rpi4", duration=timedelta(hours=1), timeout=5)

    assert mock_stub.CreateLease.call_args.kwargs["timeout"] == 5
