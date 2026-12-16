import json
import subprocess
from unittest.mock import MagicMock, patch

import pytest
import requests
from jumpstarter_driver_network.driver import TcpNetwork

from . import health
from .driver import Cuttlefish, CuttlefishError, CuttlefishTimeout

BASE = "http://localhost:2080"

_ADB_PATCHES = [
    patch("jumpstarter_driver_adb.driver.shutil.which", return_value="/usr/bin/adb"),
    patch("jumpstarter_driver_adb.driver.subprocess.run"),
]


@pytest.fixture
def drv():
    for p in _ADB_PATCHES:
        p.start()
    try:
        yield Cuttlefish(group="cvd_1", name="dev1")
    finally:
        for p in _ADB_PATCHES:
            p.stop()


def test_status_ok(requests_mock, drv):
    requests_mock.get(f"{BASE}/_debug/statusz", text="ok")
    assert drv.status() == "OK"


def test_status_connection_error(requests_mock, drv):
    requests_mock.get(f"{BASE}/_debug/statusz", exc=requests.ConnectionError)
    with pytest.raises(CuttlefishError, match="not connected"):
        drv.status()


def test_list_cvds(requests_mock, drv):
    body = {"cvds": [{"name": "dev1", "group": "cvd_1", "status": "Running"}]}
    requests_mock.get(f"{BASE}/cvds", json=body)
    result = json.loads(drv.list_cvds())
    assert result["cvds"][0]["name"] == "dev1"


def test_get_cvd(requests_mock, drv):
    body = {"cvds": [{"name": "dev1", "group": "cvd_1", "adb_port": 6520}]}
    requests_mock.get(f"{BASE}/cvds/cvd_1/dev1", json=body)
    result = json.loads(drv.get_cvd())
    assert result["cvds"][0]["adb_port"] == 6520


def test_get_cvd_http_error(requests_mock, drv):
    requests_mock.get(f"{BASE}/cvds/cvd_1/dev1", status_code=404, json={"error": "not found"})
    with pytest.raises(CuttlefishError, match="failed"):
        drv.get_cvd()


def test_create_cvd_ok(requests_mock, drv):
    """Operation returns done=false, then completes on poll."""
    requests_mock.post(f"{BASE}/cvds", json={"name": "op-1", "done": False})
    requests_mock.post(f"{BASE}/operations/op-1/:wait", json={"name": "op-1", "done": True})
    config = {"env_config": {}}
    result = json.loads(drv.create_cvd(json.dumps(config)))
    assert result["done"] is True
    history = [r for r in requests_mock.request_history if r.path == "/cvds"]
    assert history[0].json() == config


def test_create_cvd_invalid_json(drv):
    with pytest.raises(CuttlefishError, match="invalid JSON"):
        drv.create_cvd("not json {{{")


def test_wait_503_retry(requests_mock, drv):
    """503 should retry, then succeed."""
    requests_mock.post(f"{BASE}/cvds", json={"name": "op-1", "done": False})
    responses = [
        {"status_code": 503, "text": "unavailable"},
        {"status_code": 200, "json": {"name": "op-1", "done": True}},
    ]
    requests_mock.post(f"{BASE}/operations/op-1/:wait", responses)
    result = json.loads(drv.create_cvd("{}"))
    assert result["done"] is True


def test_wait_504_retry(requests_mock, drv):
    """504 should retry, then succeed."""
    requests_mock.post(f"{BASE}/cvds", json={"name": "op-1", "done": False})
    responses = [
        {"status_code": 504, "text": "timeout"},
        {"status_code": 200, "json": {"name": "op-1", "done": True}},
    ]
    requests_mock.post(f"{BASE}/operations/op-1/:wait", responses)
    result = json.loads(drv.create_cvd("{}"))
    assert result["done"] is True


def test_wait_500_error_with_body(requests_mock, drv):
    """500 with JSON error body should raise with message."""
    requests_mock.post(f"{BASE}/cvds", json={"name": "op-1", "done": False})
    requests_mock.post(
        f"{BASE}/operations/op-1/:wait",
        status_code=500,
        json={"error": "disk full", "details": "no space left"},
    )
    with pytest.raises(CuttlefishError, match="disk full"):
        drv.create_cvd("{}")


def test_wait_500_error_plain_text(requests_mock, drv):
    """500 with non-JSON body should still raise."""
    requests_mock.post(f"{BASE}/cvds", json={"name": "op-1", "done": False})
    requests_mock.post(f"{BASE}/operations/op-1/:wait", status_code=500, text="internal error")
    with pytest.raises(CuttlefishError, match="500"):
        drv.create_cvd("{}")


@patch("jumpstarter_driver_cuttlefish.driver.time.sleep")
def test_wait_timeout(mock_sleep, requests_mock, drv):
    """Operation that never completes should raise CuttlefishTimeout."""
    requests_mock.post(f"{BASE}/operations/op-1/:wait", exc=requests.Timeout)
    with pytest.raises(CuttlefishTimeout, match="timed out"):
        drv._backend.wait_for_operation("op-1", timeout=0.1)


def test_wait_connection_lost(requests_mock, drv):
    """Connection drop during polling should raise."""
    requests_mock.post(f"{BASE}/operations/op-1/:wait", exc=requests.ConnectionError)
    with pytest.raises(CuttlefishError, match="lost connection"):
        drv._backend.wait_for_operation("op-1")


def test_wait_unexpected_http_error(requests_mock, drv):
    """Non-500/503/504 error should raise."""
    requests_mock.post(f"{BASE}/operations/op-1/:wait", status_code=403, text="forbidden")
    with pytest.raises(CuttlefishError, match="failed"):
        drv._backend.wait_for_operation("op-1")


def _mock_op(requests_mock, method, path, op_name="op-1"):
    """Register mocks for an operation endpoint and its wait endpoint."""
    getattr(requests_mock, method)(f"{BASE}{path}", json={"name": op_name, "done": False})
    requests_mock.post(f"{BASE}/operations/{op_name}/:wait", json={"name": op_name, "done": True})


def test_start_cvd(requests_mock, drv):
    _mock_op(requests_mock, "post", "/cvds/cvd_1/dev1/:start")
    result = json.loads(drv.start_cvd())
    assert result["done"] is True
    assert requests_mock.request_history[0].json() == {}


def test_stop_cvd(requests_mock, drv):
    _mock_op(requests_mock, "post", "/cvds/cvd_1/dev1/:stop")
    result = json.loads(drv.stop_cvd())
    assert result["done"] is True


def test_restart_cvd(requests_mock, drv):
    _mock_op(requests_mock, "post", "/cvds/cvd_1/dev1/:restart")
    result = json.loads(drv.restart_cvd())
    assert result["done"] is True


def test_delete_cvd(requests_mock, drv):
    _mock_op(requests_mock, "delete", "/cvds/cvd_1/dev1")
    result = json.loads(drv.delete_cvd())
    assert result["done"] is True


def test_powerwash_cvd(requests_mock, drv):
    _mock_op(requests_mock, "post", "/cvds/cvd_1/dev1/:powerwash")
    result = json.loads(drv.powerwash_cvd())
    assert result["done"] is True


def test_powerbtn_cvd(requests_mock, drv):
    _mock_op(requests_mock, "post", "/cvds/cvd_1/dev1/:powerbtn")
    result = json.loads(drv.powerbtn_cvd())
    assert result["done"] is True


def test_list_operations(requests_mock, drv):
    body = {"operations": [{"name": "op-1", "done": False}]}
    requests_mock.get(f"{BASE}/operations", json=body)
    result = json.loads(drv.list_operations())
    assert len(result["operations"]) == 1


def test_get_adb_port_ok(requests_mock, drv):
    body = {"cvds": [{"name": "dev1", "group": "cvd_1", "adb_port": 6520}]}
    requests_mock.get(f"{BASE}/cvds/cvd_1/dev1", json=body)
    assert drv.get_adb_port() == "6520"


def test_get_adb_port_no_cvds(requests_mock, drv):
    requests_mock.get(f"{BASE}/cvds/cvd_1/dev1", json={"cvds": []})
    with pytest.raises(CuttlefishError, match="no ADB port"):
        drv.get_adb_port()


def test_get_adb_port_missing_field(requests_mock, drv):
    requests_mock.get(f"{BASE}/cvds/cvd_1/dev1", json={"cvds": [{"name": "dev1"}]})
    with pytest.raises(CuttlefishError, match="no ADB port"):
        drv.get_adb_port()


def test_request_timeout(requests_mock, drv):
    requests_mock.get(f"{BASE}/_debug/statusz", exc=requests.Timeout)
    with pytest.raises(CuttlefishError, match="timed out"):
        drv.status()


def test_request_non_json_response(requests_mock, drv):
    requests_mock.get(f"{BASE}/_debug/statusz", text="ok", headers={"Content-Type": "text/plain"})
    assert drv.status() == "OK"


def test_request_custom_port():
    for p in _ADB_PATCHES:
        p.start()
    try:
        drv = Cuttlefish(host="10.0.0.1", port=9090)
        assert drv._base_url == "http://10.0.0.1:9090"
    finally:
        for p in _ADB_PATCHES:
            p.stop()


def test_scheme_https():
    for p in _ADB_PATCHES:
        p.start()
    try:
        drv = Cuttlefish(scheme="https", host="10.0.0.1", port=443)
        assert drv._base_url == "https://10.0.0.1:443"
    finally:
        for p in _ADB_PATCHES:
            p.stop()


def test_expected_adb_port(drv):
    assert drv._expected_adb_port == 6520


def test_expected_adb_port_instance_2():
    for p in _ADB_PATCHES:
        p.start()
    try:
        drv = Cuttlefish(instance_num=3)
        assert drv._expected_adb_port == 6522
    finally:
        for p in _ADB_PATCHES:
            p.stop()


def test_cvd_device(drv):
    assert drv._cvd_device == "localhost:6520"


def test_get_host(drv):
    assert drv.get_host() == "localhost"


def test_get_existing_cvds_ok(requests_mock, drv):
    body = {"cvds": [{"name": "dev1", "group": "cvd_1"}]}
    requests_mock.get(f"{BASE}/cvds", json=body)
    assert len(drv._get_existing_cvds()) == 1


def test_get_existing_cvds_unreachable(requests_mock, drv):
    requests_mock.get(f"{BASE}/cvds", exc=requests.ConnectionError)
    with pytest.raises(CuttlefishError, match="not connected"):
        drv._get_existing_cvds()


def test_get_existing_cvds_non_dict(requests_mock, drv):
    requests_mock.get(f"{BASE}/cvds", text="not json")
    with pytest.raises(CuttlefishError, match="unexpected response"):
        drv._get_existing_cvds()


def test_all_cvds_rejects_malformed_entries(requests_mock, drv):
    requests_mock.get(f"{BASE}/cvds", json={"cvds": [None]})
    with pytest.raises(CuttlefishError, match="unexpected response"):
        drv._all_cvds()


def test_delete_cvds_keeps_identity_on_failure(requests_mock, drv):
    drv._cvd_group, drv._cvd_name = "cvd_9", "3"
    requests_mock.delete(f"{BASE}/cvds/cvd_9/3", status_code=500, text="boom")
    failed = drv._delete_cvds([{"group": "cvd_9", "name": "3"}])
    assert failed == ["cvd_9/3"]
    assert (drv._cvd_group, drv._cvd_name) == ("cvd_9", "3")


def test_auto_connect_adb(drv):
    drv.children["adb"] = MagicMock()
    result = drv._auto_connect_adb()
    assert result == "localhost:6520"
    drv.children["adb"].connect_device.assert_called_once_with("localhost:6520")


def test_auto_connect_adb_failure(drv):
    mock_adb = MagicMock()
    mock_adb.connect_device.side_effect = RuntimeError("fail")
    drv.children["adb"] = mock_adb
    result = drv._auto_connect_adb()
    assert result == "localhost:6520"


def test_auto_connect_adb_no_child(drv):
    drv.children.pop("adb", None)
    result = drv._auto_connect_adb()
    assert result == "localhost:6520"


def test_auto_disconnect_adb(drv):
    drv.children["adb"] = MagicMock()
    drv._auto_disconnect_adb()
    drv.children["adb"].disconnect_device.assert_called_once_with("localhost:6520")


def test_auto_disconnect_adb_failure(drv):
    mock_adb = MagicMock()
    mock_adb.disconnect_device.side_effect = RuntimeError("fail")
    drv.children["adb"] = mock_adb
    drv._auto_disconnect_adb()


def test_auto_disconnect_adb_no_child(drv):
    drv.children.pop("adb", None)
    drv._auto_disconnect_adb()


def test_wait_boot_no_adb_child(drv):
    drv.children.pop("adb", None)
    drv._wait_boot(timeout=1)


def test_wait_boot_wrapper_zero_timeout(drv):
    drv.boot_timeout = 0
    assert drv.wait_boot(timeout=0) == "OK"


@patch("jumpstarter_driver_cuttlefish.driver.subprocess.run")
def test_wait_boot_success(mock_run, drv):
    mock_adb = MagicMock()
    mock_adb.adb_path = "/usr/bin/adb"
    mock_adb.adb_env.return_value = {}
    drv.children["adb"] = mock_adb

    call_count = [0]

    def fake_run(cmd, **kwargs):
        call_count[0] += 1
        if "devices" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="localhost:6520\tdevice\n")
        if "getprop" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="1\n")
        return subprocess.CompletedProcess(cmd, 0, stdout="connected\n")

    mock_run.side_effect = fake_run
    drv._wait_boot(timeout=30)


@patch("jumpstarter_driver_cuttlefish.driver.time.sleep")
@patch("jumpstarter_driver_cuttlefish.driver.subprocess.run")
def test_wait_boot_timeout(mock_run, mock_sleep, drv):
    mock_adb = MagicMock()
    mock_adb.adb_path = "/usr/bin/adb"
    mock_adb.adb_env.return_value = {}
    drv.children["adb"] = mock_adb

    mock_run.return_value = subprocess.CompletedProcess([], 0, stdout="")
    with pytest.raises(CuttlefishTimeout, match="did not come online"):
        drv._wait_boot(timeout=0.1)


def test_cvd_power_off_stop(requests_mock, drv):
    power = drv.children["power"]
    requests_mock.post(f"{BASE}/cvds/cvd_1/dev1/:stop", json={"name": "op-1", "done": False})
    requests_mock.post(f"{BASE}/operations/op-1/:wait", json={"name": "op-1", "done": True})
    power.off()


def test_cvd_power_off_destroy(requests_mock, drv):
    drv.children["adb"] = MagicMock()
    power = drv.children["power"]
    requests_mock.delete(f"{BASE}/cvds/cvd_1/dev1", json={"name": "op-1", "done": False})
    requests_mock.post(f"{BASE}/operations/op-1/:wait", json={"name": "op-1", "done": True})
    power.off(destroy=True)
    assert drv._cvd_group is None
    assert drv._cvd_name is None


def test_cvd_power_on_existing_running(requests_mock, drv):
    drv.children["adb"] = MagicMock()
    drv.boot_timeout = 0
    power = drv.children["power"]
    requests_mock.get(
        f"{BASE}/cvds",
        json={"cvds": [{"name": "dev1", "group": "cvd_1", "status": "Running"}]},
    )
    power.on()
    assert drv._cvd_group == "cvd_1"
    assert drv._cvd_name == "dev1"


def test_cvd_power_on_existing_stopped(requests_mock, drv):
    drv.children["adb"] = MagicMock()
    drv.boot_timeout = 0
    power = drv.children["power"]
    requests_mock.get(
        f"{BASE}/cvds",
        json={"cvds": [{"name": "dev1", "group": "cvd_1", "status": "Stopped"}]},
    )
    requests_mock.post(f"{BASE}/cvds/cvd_1/dev1/:start", json={"name": "op-1", "done": False})
    requests_mock.post(f"{BASE}/operations/op-1/:wait", json={"name": "op-1", "done": True})
    power.on()
    start_request = next(r for r in requests_mock.request_history if r.url.endswith("/:start"))
    assert start_request.json() == {}


def test_cvd_power_on_existing_starting_is_not_started_again(requests_mock, drv):
    """A CVD whose start was cut short stays "Starting" while it runs: starting it again fails."""
    drv.children["adb"] = MagicMock()
    drv.boot_timeout = 0
    power = drv.children["power"]
    requests_mock.get(
        f"{BASE}/cvds",
        json={"cvds": [{"name": "dev1", "group": "cvd_1", "status": "Starting"}]},
    )
    power.on()
    assert drv._cvd_group == "cvd_1" and drv._cvd_name == "dev1"
    assert not [r for r in requests_mock.request_history if r.url.endswith("/:start")]


def test_cvd_power_on_a_cvd_that_came_up_meanwhile_is_on(requests_mock, drv):
    drv.children["adb"] = MagicMock()
    drv.boot_timeout = 0
    power = drv.children["power"]
    requests_mock.get(
        f"{BASE}/cvds",
        json={"cvds": [{"name": "dev1", "group": "cvd_1", "status": "Stopped"}]},
    )
    already = CuttlefishError("cvd start failed with exit code 255: Selected instance group is already started")
    with patch.object(type(drv), "start_cvd", side_effect=already):
        power.on()
    assert drv._cvd_group == "cvd_1"


def test_cvd_power_on_other_start_failures_are_raised(requests_mock, drv):
    drv.children["adb"] = MagicMock()
    drv.boot_timeout = 0
    power = drv.children["power"]
    requests_mock.get(
        f"{BASE}/cvds",
        json={"cvds": [{"name": "dev1", "group": "cvd_1", "status": "Stopped"}]},
    )
    failure = CuttlefishError("cvd start failed: no disk")
    with patch.object(type(drv), "start_cvd", side_effect=failure), pytest.raises(CuttlefishError, match="no disk"):
        power.on()


def test_cvd_power_on_create_new(requests_mock, drv):
    drv.children["adb"] = MagicMock()
    drv.boot_timeout = 0
    power = drv.children["power"]
    requests_mock.get(f"{BASE}/cvds", json={"cvds": []})
    requests_mock.post(f"{BASE}/cvds", json={"name": "op-1", "done": False})
    requests_mock.post(
        f"{BASE}/operations/op-1/:wait",
        json={"name": "op-1", "done": True, "cvds": [{"group": "cvd_1", "name": "dev1", "adb_port": 6520}]},
    )
    power.on()
    assert drv._cvd_group == "cvd_1"
    assert drv._cvd_name == "dev1"


def test_cvd_power_on_stale_cleanup(requests_mock, drv):
    drv.children["adb"] = MagicMock()
    drv.boot_timeout = 0
    power = drv.children["power"]
    requests_mock.get(
        f"{BASE}/cvds",
        json={
            "cvds": [
                {"name": "d1", "group": "cvd_1"},
                {"name": "d2", "group": "cvd_1"},
            ]
        },
    )
    requests_mock.delete(f"{BASE}/cvds/cvd_1/d1", json={"name": "op-d1", "done": False})
    requests_mock.delete(f"{BASE}/cvds/cvd_1/d2", json={"name": "op-d2", "done": False})
    requests_mock.post(f"{BASE}/operations/op-d1/:wait", json={"name": "op-d1", "done": True})
    requests_mock.post(f"{BASE}/operations/op-d2/:wait", json={"name": "op-d2", "done": True})
    requests_mock.post(f"{BASE}/cvds", json={"name": "op-c", "done": False})
    requests_mock.post(f"{BASE}/operations/op-c/:wait", json={"name": "op-c", "done": True})
    power.on()


def test_cvd_power_on_stale_cleanup_failure(requests_mock, drv):
    """Failed stale CVD deletion aborts instead of creating duplicate."""
    drv.children["adb"] = MagicMock()
    drv.boot_timeout = 0
    power = drv.children["power"]
    requests_mock.get(
        f"{BASE}/cvds",
        json={
            "cvds": [
                {"name": "d1", "group": "cvd_1"},
                {"name": "d2", "group": "cvd_1"},
            ]
        },
    )
    requests_mock.delete(f"{BASE}/cvds/cvd_1/d1", status_code=500, json={"error": "busy"})
    requests_mock.delete(f"{BASE}/cvds/cvd_1/d2", json={"name": "op-d2", "done": False})
    requests_mock.post(f"{BASE}/operations/op-d2/:wait", json={"name": "op-d2", "done": True})
    with pytest.raises(CuttlefishError, match="failed to delete stale CVDs"):
        power.on()


def test_cvd_power_on_port_mismatch(requests_mock, drv):
    drv.children["adb"] = MagicMock()
    drv.boot_timeout = 0
    power = drv.children["power"]
    requests_mock.get(f"{BASE}/cvds", json={"cvds": []})
    requests_mock.post(f"{BASE}/cvds", json={"name": "op-1", "done": False})
    requests_mock.post(
        f"{BASE}/operations/op-1/:wait",
        json={"name": "op-1", "done": True, "cvds": [{"group": "cvd_1", "name": "dev1", "adb_port": 9999}]},
    )
    requests_mock.delete(f"{BASE}/cvds/cvd_1/dev1", json={"name": "op-del", "done": False})
    requests_mock.post(f"{BASE}/operations/op-del/:wait", json={"name": "op-del", "done": True})
    with pytest.raises(CuttlefishError, match="adb_port 9999"):
        power.on()
    assert any(r.method == "DELETE" for r in requests_mock.request_history)


def test_cvd_power_read_not_implemented(drv):
    power = drv.children["power"]
    with pytest.raises(NotImplementedError):
        list(power.read())


def test_cvd_flasher_dump_not_implemented(drv):
    flasher = drv.children["storage"]
    with pytest.raises(NotImplementedError):
        flasher.dump("target")


def test_cvd_power_on_ignores_other_groups(requests_mock, drv):
    """CVDs from other groups are not touched."""
    drv.children["adb"] = MagicMock()
    drv.boot_timeout = 0
    power = drv.children["power"]
    requests_mock.get(
        f"{BASE}/cvds",
        json={
            "cvds": [
                {"name": "d1", "group": "other_group", "status": "Running"},
                {"name": "dev1", "group": "cvd_1", "status": "Running"},
            ]
        },
    )
    power.on()
    assert drv._cvd_group == "cvd_1"
    assert drv._cvd_name == "dev1"
    assert not any(r.method == "DELETE" for r in requests_mock.request_history)


@pytest.fixture
def managed_drv(drv, tmp_path):
    runtime_id = tmp_path / "runtime-id"
    runtime_id.write_text("first-runtime")
    drv.managed = True
    drv.runtime_id_path = str(runtime_id)
    drv.health_state_path = str(tmp_path / "health.json")
    drv.env_config = {"instances": [{"vm": {"memory_mb": 8192}}]}
    drv._health = {"state": "off", "runtime_id": "first-runtime", "runtime_id_path": str(runtime_id)}
    drv._write_health()
    return drv


def test_managed_rejects_alternate_creation(requests_mock, managed_drv):
    for config in ({}, {"env_config": {"instances": [{}, {}]}}, {"cvd": {}}, {"env_config": {}}):
        with pytest.raises(CuttlefishError, match="configured env_config"):
            managed_drv.create_cvd(json.dumps(config))
    assert requests_mock.call_count == 0


def test_managed_creation_checks_all_groups(requests_mock, managed_drv):
    requests_mock.get(f"{BASE}/cvds", json={"cvds": [{"group": "other", "name": "other"}]})
    with pytest.raises(CuttlefishError, match="already has a CVD"):
        managed_drv.create_cvd(json.dumps({"env_config": managed_drv.env_config}))
    assert all(r.method == "GET" for r in requests_mock.request_history)


def test_managed_power_creation_checks_all_groups(requests_mock, managed_drv):
    requests_mock.get(f"{BASE}/cvds", json={"cvds": [{"group": "other", "name": "other"}]})
    with pytest.raises(CuttlefishError, match="already has a CVD"):
        managed_drv.children["power"].on()
    assert all(r.method == "GET" for r in requests_mock.request_history)


@pytest.mark.parametrize("status,healthy", [("Starting", True), ("Running", True), ("Stopped", False)])
def test_managed_health_after_power_on_adopts_an_active_cvd(requests_mock, managed_drv, status, healthy):
    """Power on adopts a CVD a cut-short start left "Starting"; the liveness probe must agree it is up."""
    managed_drv.children["adb"] = MagicMock()
    managed_drv.boot_timeout = 0
    managed_drv._health.update(managed_drv._backend.health_fields(), ports=[])
    cvd = {"name": "dev1", "group": "cvd_1", "status": "Starting"}
    requests_mock.get(f"{BASE}/cvds", json={"cvds": [cvd]})
    managed_drv.children["power"].on()
    assert not [r for r in requests_mock.request_history if r.url.endswith("/:start")]

    inventory = [dict(cvd, status=status)]
    with patch("jumpstarter_driver_cuttlefish.health.http_reachable"), \
         patch("jumpstarter_driver_cuttlefish.health.http_inventory", return_value=inventory), \
         patch("jumpstarter_driver_cuttlefish.health.listening_ports", return_value=set()):
        if healthy:
            health.check(managed_drv.health_state_path)
        else:
            with pytest.raises(RuntimeError, match="stopped unexpectedly"):
                health.check(managed_drv.health_state_path)


@pytest.mark.parametrize("operation,suffix,expected", [
    ("stop_cvd", "/:stop", "off"),
    ("restart_cvd", "/:restart", "running"),
    ("powerwash_cvd", "/:powerwash", "running"),
])
def test_managed_resolves_identity_after_concurrent_create(requests_mock, managed_drv, operation, suffix, expected):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    owner = threading.get_ident()
    waiting = threading.Event()
    lock = managed_drv._operation_lock

    class ObservedLock:
        def __enter__(self):
            if threading.get_ident() != owner:
                waiting.set()
            lock.acquire()

        def __exit__(self, *args):
            lock.release()

    managed_drv._operation_lock = ObservedLock()
    requests_mock.get(f"{BASE}/cvds", json={"cvds": []})
    requests_mock.post(f"{BASE}/cvds", json={"cvds": [{"group": "new-group", "name": "new-device"}]})
    requests_mock.post(f"{BASE}/cvds/new-group/new-device{suffix}", json={})
    with ThreadPoolExecutor(1) as pool:
        with lock:
            pending = pool.submit(getattr(managed_drv, operation))
            assert waiting.wait(5), "operation did not attempt to acquire the lifecycle lock"
            managed_drv.create_cvd(json.dumps({"env_config": managed_drv.env_config}))
        pending.result(timeout=5)
    assert requests_mock.last_request.url == f"{BASE}/cvds/new-group/new-device{suffix}"
    assert managed_drv._health["state"] == expected


def test_managed_serializes_creation(managed_drv):
    from concurrent.futures import ThreadPoolExecutor

    inventory = []

    def create(*args):
        inventory.append({"group": "cvd_1", "name": "dev1"})
        return {"cvds": inventory}

    def attempt():
        try:
            managed_drv.create_cvd(json.dumps({"env_config": managed_drv.env_config}))
            return True
        except CuttlefishError:
            return False

    with patch.object(managed_drv._backend, "list_cvds", side_effect=lambda: {"cvds": inventory}), \
         patch.object(managed_drv._backend, "operate", side_effect=create), ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(lambda _: attempt(), range(2))) == [False, True]
    assert len(inventory) == 1


@pytest.mark.parametrize("operation,expected", [
    ("start_cvd", "running"), ("stop_cvd", "off"), ("delete_cvd", "off"),
    ("restart_cvd", "running"), ("powerwash_cvd", "running"), ("reset_host", "off"),
])
def test_managed_records_power_intent(managed_drv, operation, expected):
    from pathlib import Path

    def perform(*args):
        assert json.loads(Path(managed_drv.health_state_path).read_text())["state"] == "transition"
        return {}

    with patch.object(managed_drv._backend, "operate", side_effect=perform):
        getattr(managed_drv, operation)()
    state = json.loads(Path(managed_drv.health_state_path).read_text())
    assert state["state"] == expected
    assert "deadline" not in state


def test_managed_records_failed_operation(managed_drv):
    from pathlib import Path

    with (
        patch.object(managed_drv._backend, "operate", side_effect=CuttlefishError("runtime died")),
        pytest.raises(CuttlefishError),
    ):
        managed_drv.start_cvd()
    assert json.loads(Path(managed_drv.health_state_path).read_text())["state"] == "failed"


def test_managed_initialization_preserves_startup_runtime_id(drv, tmp_path):
    from .health import initialize

    runtime_id = tmp_path / "runtime-id"
    runtime_id.write_text("runtime-1")
    state_path = tmp_path / "health.json"
    initialize(str(state_path), str(runtime_id), BASE)
    config = {"managed": True, "runtime_id_path": str(runtime_id), "health_state_path": str(state_path),
              "env_config": {"instances": [{}]}, "health_ports": [7681]}
    instance = Cuttlefish(**config)  # ty: ignore[invalid-argument-type]
    assert instance._health["runtime_id"] == "runtime-1"
    assert instance._health["ports"] == [7681]
    instance.close()
    runtime_id.write_text("runtime-2")
    with pytest.raises(CuttlefishError, match="restarted"):
        Cuttlefish(**config)  # ty: ignore[invalid-argument-type]


@pytest.mark.parametrize("instance,error", [
    ({}, "loads images from None"),
    ({"disk": None}, "loads images from None"),
    ({"disk": {"default_build": "@ab/aosp-main/aosp_cf_x86_64_phone"}}, "loads images from @ab/aosp-main"),
    ({"disk": {"default_build": "/images"}, "boot": {"kernel": {"build": "/kernels"}}}, "sets boot.kernel"),
    ({"disk": {"default_build": "/images", "super": {"system": "/gsi"}}}, "sets disk.super"),
])
def test_flashing_needs_the_cvd_to_boot_from_images_dir(drv, instance, error):
    # Otherwise a flash would succeed and change nothing the CVD boots. (drv
    # stands in for adb, which constructing a driver needs.)
    with pytest.raises(CuttlefishError, match=error):
        Cuttlefish(images_dir="/images", env_config={"instances": [instance]})
    Cuttlefish(images_dir="/images", env_config={"instances": [{"disk": {"default_build": "/images/"}, "boot": None}]})


# --- WebRTC display over the lease ---


def test_webrtc_children_are_opt_in(drv):
    assert "webui" not in drv.children and "turn" not in drv.children


def test_webrtc_children_stay_pod_local():
    for p in _ADB_PATCHES:
        p.start()
    try:
        driver = Cuttlefish(group="cvd_1", name="dev1", webui_port=2090, turn_port=3478)
    finally:
        for p in _ADB_PATCHES:
            p.stop()
    # Both are loopback in the runtime Pod: reachable only by forwarding them
    # through the lease, never by connecting to the Pod.
    for name, port in (("webui", 2090), ("turn", 3478)):
        child = driver.children[name]
        assert isinstance(child, TcpNetwork)
        assert (child.host, child.port) == ("127.0.0.1", port)


def test_webrtc_config_reports_inventory_device_id(requests_mock, drv):
    requests_mock.get(f"{BASE}/cvds/cvd_1/dev1", json={"cvds": [{"webrtc_device_id": "cvd_9-1-1"}]})
    assert json.loads(drv.get_webrtc_config())["device_id"] == "cvd_9-1-1"


def test_webrtc_config_propagates_inventory_failure(requests_mock, drv):
    requests_mock.get(f"{BASE}/cvds/cvd_1/dev1", exc=requests.ConnectionError)
    with pytest.raises(CuttlefishError):
        drv.get_webrtc_config()


@pytest.mark.parametrize("inventory", [None, {}, {"cvds": None}, {"cvds": []},
                                       {"cvds": [{}]}, {"cvds": [None]},
                                       {"cvds": [{"webrtc_device_id": 123}]}])
def test_webrtc_config_requires_inventory_device_id(requests_mock, drv, inventory):
    requests_mock.get(f"{BASE}/cvds/cvd_1/dev1", json=inventory)
    with pytest.raises(CuttlefishError, match="no WebRTC device ID"):
        drv.get_webrtc_config()
