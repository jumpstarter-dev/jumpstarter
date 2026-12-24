from .base import Scenario
from .lease_scheduling import LeaseScheduling

SCENARIOS: dict[str, type[Scenario]] = {s.name: s for s in (LeaseScheduling,)}

__all__ = ["SCENARIOS", "Scenario"]
