import logging
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from anyio import EndOfStream, TypedAttributeSet, typed_attribute
from anyio.abc import ObjectStream
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    Task,
    TaskID,
    TextColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)

logger = logging.getLogger(__name__)


def _fmt_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1000:
            return f"{n:.1f} {unit}" if unit != "B" else f"{n:.0f} {unit}"
        n /= 1000
    return f"{n:.1f} TB"


def _log_progress(task: Task) -> str:
    pct_str = f"{task.percentage:.1f}%" if task.total else "?"
    total_str = _fmt_bytes(task.total) if task.total is not None else "?"
    speed_str = f"{_fmt_bytes(task.speed)}/s" if task.speed else "?"
    elapsed_str = str(timedelta(seconds=int(task.elapsed or 0)))
    return (
        f"transfer: {pct_str} | {_fmt_bytes(task.completed)} / {total_str}"
        f" | {speed_str} | elapsed {elapsed_str}"
    )


class ProgressAttribute(TypedAttributeSet):
    total: float = typed_attribute()


@dataclass(kw_only=True)
class ProgressStream(ObjectStream[bytes]):
    stream: ObjectStream
    logging: bool = False

    __prog: Progress | None = field(init=False, default=None)
    __recv: TaskID | None = field(init=False, default=None)
    __send: TaskID | None = field(init=False, default=None)
    __last: datetime = field(init=False, default_factory=lambda: datetime.now(tz=UTC))

    def __post_init__(self):
        if hasattr(super(), "__post_init__"):
            super().__post_init__()  # ty: ignore[missing-attribute]

        self.__prog = Progress(
            TextColumn("[progress.description]{task.description}"),
            BarColumn(),
            TransferSpeedColumn(),
            DownloadColumn(),
            TextColumn("Elapsed:"),
            TimeElapsedColumn(),
            TextColumn("Remaining:"),
            TimeRemainingColumn(),
            disable=self.logging or os.environ.get("TERM") == "dumb",
        )

    def __del__(self):
        self.__stop()

    def __stop(self):
        if self.__prog is not None and self.__prog.live.is_started:
            self.__prog.stop()

    def __add_task(self) -> TaskID:
        assert self.__prog is not None
        self.__prog.start()
        return self.__prog.add_task("transfer", total=self.stream.extra(ProgressAttribute.total, None))

    def __finish(self, task: TaskID | None):
        """End ``task``'s transfer; stop the bar once no transfer is still going.

        A resource stays open for the whole driver call that uses it, long
        after its transfer is over, so waiting for ``aclose`` would leave the
        bar live, still counting, under whatever the call prints meanwhile.
        """
        assert self.__prog is not None
        if task is not None:
            self.__prog.stop_task(task)
        if all(t.stop_time is not None for t in self.__prog.tasks):
            self.__stop()

    async def receive(self):
        assert self.__prog is not None
        try:
            item = await self.stream.receive()
        except EndOfStream:
            self.__finish(self.__recv)
            raise
        # The task starts with the first item: the receiving end of a download
        # ends at once, and must not leave an empty bar behind.
        if self.__recv is None:
            self.__recv = self.__add_task()

        self.__prog.advance(self.__recv, len(item))
        if self.logging and (datetime.now(tz=UTC) - self.__last > timedelta(seconds=2)):
            self.__last = datetime.now(tz=UTC)
            logger.info(_log_progress(self.__prog.tasks[self.__recv]))

        return item

    async def send(self, item):
        assert self.__prog is not None
        if self.__send is None:
            self.__send = self.__add_task()

        self.__prog.advance(self.__send, len(item))
        if self.logging and (datetime.now(tz=UTC) - self.__last > timedelta(seconds=2)):
            self.__last = datetime.now(tz=UTC)
            logger.info(_log_progress(self.__prog.tasks[self.__send]))

        await self.stream.send(item)

    async def send_eof(self):
        self.__finish(self.__send)
        await self.stream.send_eof()

    async def aclose(self):
        try:
            await self.stream.aclose()
        finally:
            self.__stop()
