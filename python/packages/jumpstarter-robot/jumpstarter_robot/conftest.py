"""Shared fixtures: fresh session state per test and in-process Robot Framework runs."""

from __future__ import annotations

import faulthandler
import gc
import os
import sys
import textwrap
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from robot.running.namespace import IMPORTER

from .testing import reset
from jumpstarter.config.env import JUMPSTARTER_HOST

# Seconds one test may take, its setup and teardown included, before the run is ended with every thread's traceback on
# stderr. A hang (a portal that never answers, a stream that never ends) otherwise runs until CI's job timeout, an
# hour of a shared runner, and says nothing about where it was. faulthandler's watchdog is a C thread: it fires while
# the hang holds a lock or the GIL, and it uses no signal, so it leaves alone the SIGALRM these tests raise themselves
# (pytest-timeout's default method would take that over). 0 turns it off, for a debugger.
TEST_TIMEOUT = float(os.environ.get("JUMPSTARTER_ROBOT_TEST_TIMEOUT", "120"))
#
# faulthandler keeps one scheduled dump per process, and pytest's own faulthandler plugin cancels it whenever a phase
# fails (pytest_exception_interact, --pdb or not) and replaces it with its own, which does not exit, when
# faulthandler_timeout is set. So the deadline is the test's, kept here, and the watchdog is armed again for what is
# left of it at the start of every phase and after every failure: a teardown that hangs after a failed test is bounded
# too.
_deadline: float | None = None


def _arm() -> None:
    if _deadline is not None:
        faulthandler.dump_traceback_later(
            max(1.0, _deadline - time.monotonic()), exit=True, file=sys.__stderr__ or sys.stderr
        )


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item, nextitem):
    global _deadline
    if TEST_TIMEOUT > 0:
        _deadline = time.monotonic() + TEST_TIMEOUT
        _arm()
    try:
        yield
    finally:
        if _deadline is not None:
            _deadline = None
            faulthandler.cancel_dump_traceback_later()


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    _arm()


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_call(item):
    _arm()


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_teardown(item, nextitem):
    _arm()


@pytest.hookimpl(trylast=True)
def pytest_exception_interact(node, call, report):
    _arm()


@pytest.fixture(autouse=True)
def fresh_sessions(monkeypatch):
    """Every test starts with no sessions, factories, scoped resources or shell."""
    monkeypatch.delenv(JUMPSTARTER_HOST, raising=False)
    monkeypatch.delenv("JMP_LEASE", raising=False)
    monkeypatch.delenv("JMP_LEASE_MEMBERS", raising=False)
    monkeypatch.delenv("JMP_LEASE_FORWARDS", raising=False)
    _forget_drivers()
    yield
    _forget_drivers()


def _forget_drivers() -> None:
    """Drop earlier tests' Driver instances, which ``instances()`` (a WeakSet) would still list.

    Robot Framework keeps the libraries of the last in-process run in its
    import cache until the next run starts, so clear that cache too.
    """
    reset()
    IMPORTER.reset()
    gc.collect()


@dataclass
class RobotRun:
    rc: int
    tests: dict[str, Any]
    result: Any

    def status(self, name: str) -> str:
        return self.tests[name].status

    def message(self, name: str) -> str:
        return self.tests[name].message

    def assert_passed(self) -> None:
        failed = {name: t.message for name, t in self.tests.items() if t.status != "PASS"}
        assert not failed, failed
        assert self.rc == 0


def write(directory: Path, name: str, content: str) -> Path:
    """Write a dedented test file and return its path."""
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(content).lstrip())
    return path


@pytest.fixture
def run_robot(tmp_path):
    """Run Robot Framework in this process and return the rc and per-test results."""
    import robot
    from robot.api import ExecutionResult

    runs = iter(range(1000))

    def run(*sources: Path, **options: Any) -> RobotRun:
        out = tmp_path / f"results-{next(runs)}"
        out.mkdir()
        output = out / "output.xml"
        rc = robot.run(
            *map(str, sources),
            outputdir=str(out),
            output=str(output),
            report="NONE",
            log="NONE",
            console="none",
            **options,
        )
        result = ExecutionResult(str(output))
        return RobotRun(rc, {test.name: test for test in result.suite.all_tests}, result)

    return run
