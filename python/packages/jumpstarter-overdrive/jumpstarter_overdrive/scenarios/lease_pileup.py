import time
from typing import Any

from anyio import create_task_group, move_on_after, sleep

from ..config import Load, NonNegativeDimension
from ..context import StepContext, ms
from .lease_scheduling import LeaseScheduling, LeaseSchedulingLoad


class LeasePileupLoad(LeaseSchedulingLoad):
    # Fixed within a step's measurement window; ranges vary it between steps.
    retained: NonNegativeDimension = 0


class LeasePileup(LeaseScheduling):
    name = "lease-pileup"
    description = "Normal lease cycles on top of a fixed set of ended leases retained from setup."
    load_model = LeasePileupLoad
    setup_metrics = ("prefill_ms",)

    def __init__(self) -> None:
        self._retained: dict[str, tuple[str, str]] = {}

    def objects(self, step: Load) -> dict[str, int]:
        objects = super().objects(step)
        objects["leases"] = step.n("concurrent_leases") + step.n("retained")
        return objects

    async def setup(self, ctx: StepContext, step: Load) -> None:
        assert isinstance(step, LeasePileupLoad)
        await super().setup(ctx, step)
        self._retained = {}
        started = time.monotonic()
        if step.n("retained"):
            self._retained = await self._prefill(ctx, step)
            await self._verify_retained(ctx, self._retained, step.operation_timeout)
        ctx.recorder.write(
            {
                "setup": True,
                "outcome": "ok",
                "prefill_ms": ms(time.monotonic() - started),
                "retained": len(self._retained),
            }
        )

    async def _prefill(self, ctx: StepContext, step: LeasePileupLoad) -> dict[str, tuple[str, str]]:
        """Create the retained set with ordinary cycles; only a confirmed end is kept."""
        clients = sorted(ctx.clients.items())
        expected: dict[str, tuple[str, str]] = {}
        pending = iter(range(step.n("retained")))

        async def worker(slot: int) -> None:
            client_name, service = clients[slot]
            for _ in pending:
                record: dict[str, Any] = {}
                await self._cycle(ctx, step, service, client_name, record, retain=True)
                expected[record["lease"]] = (record["retained_uid"], client_name)

        async with create_task_group() as tg:
            for slot in range(step.n("concurrent_leases")):
                tg.start_soon(worker, slot)
        return expected

    async def _verify_retained(self, ctx: StepContext, expected: dict[str, tuple[str, str]], timeout: float) -> None:
        """The exact expected set must be listed as ended, with our UID, labels and client binding."""
        last_problems: list[str] = []
        # One budget covers every list call and retry, not just the sleeps between them.
        with move_on_after(timeout) as scope:
            while True:
                items = await ctx.kube.list_leases(ctx.selector)
                found, problems = self._index_listed(items)
                problems = self._retained_problems(ctx, expected, found, problems)
                if not problems:
                    return
                last_problems = problems
                await sleep(1.0)
        if scope.cancelled_caught:
            # Keep the last exact-set diagnostics: a timeout must not hide what was wrong.
            detail = f": {'; '.join(last_problems[:8])}" if last_problems else ""
            raise RuntimeError(f"retained lease verification timed out after {timeout:g}s{detail}")
        raise RuntimeError("retained lease verification ended without a result")

    @staticmethod
    def _index_listed(items: list[Any]) -> tuple[dict[str, dict[str, Any]], list[str]]:
        """Index usable lease snapshots; malformed or duplicate entries are problems, never success."""
        if not isinstance(items, list):
            return {}, ["lease listing is not a list"]
        found: dict[str, dict[str, Any]] = {}
        problems = []
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                problems.append(f"listed lease {index} is not an object")
                continue
            metadata = item.get("metadata")
            if not isinstance(metadata, dict):
                problems.append(f"listed lease {index} has no metadata object")
                continue
            name = metadata.get("name")
            if not isinstance(name, str) or not name:
                problems.append(f"listed lease {index} has no usable name")
                continue
            if name in found:
                problems.append(f"{name}: listed more than once")
                continue
            found[name] = item
        return found, problems

    @staticmethod
    def _retained_problems(  # noqa: C901 - a linear field-by-field boundary check
        ctx: StepContext,
        expected: dict[str, tuple[str, str]],
        found: dict[str, dict[str, Any]],
        problems: list[str],
    ) -> list[str]:
        problems = list(problems)
        if set(found) != set(expected):
            missing = sorted(set(expected) - set(found))
            extra = sorted(set(found) - set(expected))
            if missing:
                problems.append(f"{len(missing)} expected lease(s) missing, first {missing[0]}")
            if extra:
                problems.append(f"{len(extra)} unexpected lease(s), first {extra[0]}")
            return problems
        for name, (uid, client_name) in expected.items():
            item = found[name]
            metadata = item.get("metadata")
            metadata = metadata if isinstance(metadata, dict) else {}
            labels = metadata.get("labels")
            labels = labels if isinstance(labels, dict) else {}
            spec = item.get("spec")
            spec = spec if isinstance(spec, dict) else {}
            status = item.get("status")
            status = status if isinstance(status, dict) else {}
            client_ref = spec.get("clientRef")
            client_ref = client_ref if isinstance(client_ref, dict) else {}
            if metadata.get("uid") != uid:
                problems.append(f"{name}: uid changed")
            if any(labels.get(key) != value for key, value in ctx.labels.items()):
                problems.append(f"{name}: pool labels changed")
            if client_ref.get("name") != client_name:
                problems.append(f"{name}: client binding changed")
            if status.get("ended") is not True:
                problems.append(f"{name}: end not confirmed")
            # The controller persists status.ended first and only then updates the
            # metadata with the label, so a snapshot can be ended but not yet labeled.
            # The label never goes into the selector: extras and the zero control
            # must stay visible to the exact-set check.
            if labels.get("jumpstarter.dev/lease-ended") != "true":
                problems.append(f"{name}: ended label not set")
            if metadata.get("deletionTimestamp") is not None:
                problems.append(f"{name}: lease is terminating")
        return problems

    async def run_step(self, ctx: StepContext, step: Load) -> None:
        await super().run_step(ctx, step)
        # Boundary check, not a continuous guarantee: measured cycles must not have added to
        # or removed from the retained set. For the zero-retained control this verifies that
        # no measured lease was left behind.
        await self._verify_retained(ctx, self._retained, step.operation_timeout)
