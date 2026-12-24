import time

from anyio import sleep

from ..config import Load, NonNegativeDimension
from ..context import StepContext, ms
from .base import Scenario


class IdleFleetLoad(Load):
    exporters: NonNegativeDimension


class IdleFleet(Scenario):
    name = "idle-fleet"
    description = "Keep mock exporters online with no clients or leases; observe the idle fleet's cost."
    load_model = IdleFleetLoad
    metrics = ()
    setup_metrics = ("startup_ms",)
    table_metric = "none"

    def objects(self, step: Load) -> dict[str, int]:
        return {"exporters": step.n("exporters")}

    async def setup(self, ctx: StepContext, step: Load) -> None:
        started = time.monotonic()
        await ctx.create_clients_and_mock_exporters(clients=0, exporters=step.n("exporters"))
        await ctx.wait_for_available_exporters()
        ctx.recorder.write({"setup": True, "outcome": "ok", "startup_ms": ms(time.monotonic() - started)})

    async def run_step(self, ctx: StepContext, step: Load) -> None:
        # No cycles: the measurement is the configured idle window. Resource and controller
        # metrics cover it through the runner, and the watch supplies the capacity-loss check.
        start = time.monotonic()
        warm_end = start + step.warmup
        end = warm_end + step.duration
        ctx.window = (warm_end, end)
        try:
            await sleep(step.warmup + step.duration)
        finally:
            ctx.window = (warm_end, max(warm_end, min(time.monotonic(), end)))
            ctx.lost_exporters = ctx.exporters_lost_during_measurement()
