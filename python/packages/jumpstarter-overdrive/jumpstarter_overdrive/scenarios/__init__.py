from .base import Scenario
from .client_churn import ClientChurn
from .exporter_churn import ExporterChurn
from .lease_scheduling import LeaseScheduling

SCENARIOS: dict[str, type[Scenario]] = {s.name: s for s in (LeaseScheduling, ClientChurn, ExporterChurn)}

__all__ = ["SCENARIOS", "Scenario"]
