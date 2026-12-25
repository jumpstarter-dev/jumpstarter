from .base import Scenario
from .client_churn import ClientChurn
from .lease_scheduling import LeaseScheduling

SCENARIOS: dict[str, type[Scenario]] = {s.name: s for s in (LeaseScheduling, ClientChurn)}

__all__ = ["SCENARIOS", "Scenario"]
