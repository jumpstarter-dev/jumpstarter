import os
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from anyio import EndOfStream
from anyio.abc import ObjectStream

from jumpstarter.streams.progress import ProgressStream, _fmt_bytes

pytestmark = pytest.mark.anyio


class _BytesStream(ObjectStream[bytes]):
    def extra(self, attribute, default=None):  # ty: ignore[override-of-final-method]
        return default

    async def receive(self):
        return b"x" * 1024

    async def send(self, item):
        pass

    async def send_eof(self):
        pass

    async def aclose(self):
        pass


def test_rich_bar_disabled_when_logging():
    ps = ProgressStream(stream=_BytesStream(), logging=True)
    assert ps._ProgressStream__prog.disable is True  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]


def test_rich_bar_enabled_when_not_logging():
    with patch.dict(os.environ, {"TERM": "xterm"}):
        ps = ProgressStream(stream=_BytesStream(), logging=False)
    assert ps._ProgressStream__prog.disable is False  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]


async def test_logging_emits_plain_text():
    ps = ProgressStream(stream=_BytesStream(), logging=True)
    ps._ProgressStream__last = datetime.now(tz=UTC) - timedelta(seconds=10)  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    with patch("jumpstarter.streams.progress.logger") as mock_logger:
        await ps.receive()

    mock_logger.info.assert_called_once()
    msg = mock_logger.info.call_args[0][0]
    assert "━" not in msg
    assert "elapsed" in msg


async def test_no_logging_skips_log_call():
    with patch.dict(os.environ, {"TERM": "dumb"}):
        ps = ProgressStream(stream=_BytesStream(), logging=False)
    ps._ProgressStream__last = datetime.now(tz=UTC) - timedelta(seconds=10)  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    with patch("jumpstarter.streams.progress.logger") as mock_logger:
        await ps.receive()

    mock_logger.info.assert_not_called()


async def test_send_without_prior_receive_does_not_crash():
    ps = ProgressStream(stream=_BytesStream(), logging=True)
    await ps.send(b"hello world")


class _FailingCloseStream(_BytesStream):
    async def aclose(self):
        raise OSError("close failed")


async def test_aclose_stops_the_rich_bar():
    with patch.dict(os.environ, {"TERM": "xterm"}):
        ps = ProgressStream(stream=_BytesStream(), logging=False)
    await ps.receive()
    prog = ps._ProgressStream__prog  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    assert prog.live.is_started

    await ps.aclose()

    assert not prog.live.is_started


async def test_aclose_stops_the_rich_bar_when_closing_the_stream_fails():
    with patch.dict(os.environ, {"TERM": "xterm"}):
        ps = ProgressStream(stream=_FailingCloseStream(), logging=False)
    await ps.receive()
    prog = ps._ProgressStream__prog  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    with pytest.raises(OSError, match="close failed"):
        await ps.aclose()

    assert not prog.live.is_started


class _ChunksStream(_BytesStream):
    """Gives ``count`` chunks, then ends, like a file being uploaded."""

    def __init__(self, count: int):
        self.count = count

    async def receive(self):
        if self.count == 0:
            raise EndOfStream
        self.count -= 1
        return b"x" * 1024


def _live_progress(stream: ObjectStream) -> ProgressStream:
    with patch.dict(os.environ, {"TERM": "xterm"}):
        return ProgressStream(stream=stream, logging=False)


async def test_the_bar_stops_once_an_upload_ends():
    ps = _live_progress(_ChunksStream(2))
    prog = ps._ProgressStream__prog  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    assert [len(chunk) async for chunk in ps] == [1024, 1024]

    # The resource is still open (the driver call goes on), the bar is not.
    assert not prog.live.is_started
    assert prog.tasks[0].completed == 2048


async def test_a_download_leaves_no_empty_bar_and_stops_once_it_ends():
    ps = _live_progress(_ChunksStream(0))
    prog = ps._ProgressStream__prog  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]

    # The local end of a download has nothing to send.
    with pytest.raises(EndOfStream):
        await ps.receive()
    assert prog.tasks == []

    await ps.send(b"x" * 1024)
    assert prog.live.is_started
    await ps.send_eof()

    assert not prog.live.is_started
    assert [task.completed for task in prog.tasks] == [1024]


async def test_the_bar_stays_while_the_other_direction_still_transfers():
    ps = _live_progress(_ChunksStream(1))
    prog = ps._ProgressStream__prog  # type: ignore[attr-defined]  # ty: ignore[missing-attribute]
    await ps.receive()
    await ps.send(b"x" * 1024)

    with pytest.raises(EndOfStream):
        await ps.receive()
    assert prog.live.is_started

    await ps.send_eof()
    assert not prog.live.is_started


def test_fmt_bytes_adapts_units():
    assert _fmt_bytes(500) == "500 B"
    assert _fmt_bytes(1500) == "1.5 KB"
    assert _fmt_bytes(1_500_000) == "1.5 MB"
    assert _fmt_bytes(1_500_000_000) == "1.5 GB"


def test_log_progress_unknown_total_shows_question_mark():
    from rich.progress import Progress, TextColumn

    from jumpstarter.streams.progress import _log_progress

    p = Progress(TextColumn("{task.description}"), disable=True)
    p.start()
    tid = p.add_task("transfer", total=None)
    p.advance(tid, 512 * 1024)
    msg = _log_progress(p.tasks[tid])
    p.stop()

    assert "0.0%" not in msg
    assert msg.startswith("transfer: ?")


def test_log_progress_known_total_shows_percentage():
    from rich.progress import Progress, TextColumn

    from jumpstarter.streams.progress import _log_progress

    p = Progress(TextColumn("{task.description}"), disable=True)
    p.start()
    tid = p.add_task("transfer", total=1_000_000)
    p.advance(tid, 500_000)
    msg = _log_progress(p.tasks[tid])
    p.stop()

    assert "50.0%" in msg


def test_log_progress_zero_total_shows_zero_bytes_not_question_mark():
    from rich.progress import Progress, TextColumn

    from jumpstarter.streams.progress import _log_progress

    p = Progress(TextColumn("{task.description}"), disable=True)
    p.start()
    tid = p.add_task("transfer", total=0)
    msg = _log_progress(p.tasks[tid])
    p.stop()

    assert "/ 0 B" in msg
    assert "/ ?" not in msg


class _PostInitRecorder:
    def __post_init__(self):
        self.next_post_init_ran = True


class _ProgressStreamWithPostInitMixin(ProgressStream, _PostInitRecorder):
    pass


def test_post_init_runs_the_post_init_of_a_mixin_after_the_stream():
    stream = _ProgressStreamWithPostInitMixin(stream=_BytesStream(), logging=True)

    assert stream.next_post_init_ran
