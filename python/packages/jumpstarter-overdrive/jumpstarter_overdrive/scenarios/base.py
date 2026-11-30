from typing import ClassVar

from ..config import Load
from ..context import StepContext


class Scenario:
    """A workload: setup and cleanup run outside the measurement window, run_step inside it."""

    name: ClassVar[str]
    description: ClassVar[str]
    load_model: ClassVar[type[Load]]
    # Per-operation latency fields that summaries report percentiles for.
    metrics: ClassVar[tuple[str, ...]]
    # The metric shown in the console table.
    table_metric: ClassVar[str]

    def objects(self, step: Load) -> dict[str, int]:
        """The most "clients", "exporters" and "leases" a step has at once, checked against namespace quotas."""
        return {}

    async def setup(self, ctx: StepContext, step: Load) -> None:
        pass

    async def run_step(self, ctx: StepContext, step: Load) -> None:
        raise NotImplementedError

    async def cleanup(self, ctx: StepContext) -> list[str]:
        return await ctx.delete_owned_resources()
