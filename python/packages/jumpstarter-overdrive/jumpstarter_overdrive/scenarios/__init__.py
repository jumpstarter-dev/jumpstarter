from .base import Scenario
from .client_churn import ClientChurn
from .exporter_churn import ExporterChurn
from .lease_scheduling import LeaseScheduling
from .router_traffic import RouterTraffic

SCENARIOS: dict[str, type[Scenario]] = {s.name: s for s in (LeaseScheduling, ClientChurn, ExporterChurn, RouterTraffic)}

__all__ = ["SCENARIOS", "Scenario"]
