"""Fail any test that opens a TCP connection to another machine.

Unit tests reach servers on the machine that runs them. A connection to
anywhere else makes a test slow and dependent on the outside world, and it
tends to go unnoticed, so it fails here instead. A test that is meant to
download something says so with ``@pytest.mark.internet``.

The Makefile loads this with ``-p``: python/conftest.py does not reach the
packages that have their own pytest configuration.
"""

import functools
import socket

import pytest

_internet_allowed = False


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "internet: the test downloads from the internet (run offline with -m 'not internet')"
    )


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item):
    # Covers the item's fixtures too: a session fixture downloads during the first test that uses it.
    global _internet_allowed
    _internet_allowed = item.get_closest_marker("internet") is not None
    try:
        return (yield)
    finally:
        _internet_allowed = False


@functools.cache
def _on_this_machine(family: socket.AddressFamily, host: str) -> bool:
    # An address belongs to this machine exactly when a socket can be bound to it.
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as probe:
            probe.bind((host, 0))
    except OSError:
        return False
    return True


@pytest.fixture(autouse=True, scope="session")
def _no_outbound_connections():
    connect = socket.socket.connect

    def guarded_connect(self, address):
        if (
            not _internet_allowed
            and self.family in (socket.AF_INET, socket.AF_INET6)
            and self.type == socket.SOCK_STREAM
            and not _on_this_machine(self.family, address[0])
        ):
            raise RuntimeError(
                f"test opened a connection to {address[0]}:{address[1]}, which is not this machine; "
                "mock the call, or mark the test with @pytest.mark.internet"
            )
        return connect(self, address)

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(socket.socket, "connect", guarded_connect)
        yield
