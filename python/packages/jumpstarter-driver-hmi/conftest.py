import pytest


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def hmi_as_the_exporter_declares_it(monkeypatch):
    """An HMI is tested as its exporter declares it: the framed stream a client makes itself of a WebRTC HMI (see
    ``restream.py``) depends on what is installed on the machine that runs the tests. A test of that stream says
    so itself.
    """
    monkeypatch.setattr("jumpstarter_driver_hmi.restream.available", lambda: False)
