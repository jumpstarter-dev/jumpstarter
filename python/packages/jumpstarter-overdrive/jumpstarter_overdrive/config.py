import os
import re
from pathlib import Path
from typing import Annotated, Any, Literal, Self

import yaml
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, PositiveInt, model_validator

_DURATION = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s|m|h)?\s*$")
_UNITS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0, None: 1.0}


def parse_duration(value: Any) -> Any:
    """Accept seconds as a number or a string such as ``500ms``, ``10s``, ``2m``."""
    if isinstance(value, str):
        match = _DURATION.match(value)
        if not match:
            raise ValueError(f"invalid duration {value!r}, expected e.g. 500ms, 10s or 2m")
        return float(match[1]) * _UNITS[match[2]]
    return value


Duration = Annotated[float, BeforeValidator(parse_duration), Field(ge=0, allow_inf_nan=False)]


class Range(BaseModel):
    model_config = ConfigDict(extra="forbid")

    min: PositiveInt
    max: PositiveInt
    step: PositiveInt

    @model_validator(mode="after")
    def _check_bounds(self) -> Self:
        if self.max < self.min:
            raise ValueError(f"range max ({self.max}) must be >= min ({self.min})")
        return self

    def values(self) -> list[int]:
        return list(range(self.min, self.max + 1, self.step))


Dimension = PositiveInt | Range


class Load(BaseModel):
    """Timing shared by every scenario; scenarios add their own dimensions.

    Ranges advance together, so all of them must yield the same number of steps.
    """

    model_config = ConfigDict(extra="forbid")

    warmup: Duration = 10.0
    duration: Duration = Field(default=60.0, gt=0)
    repetitions: PositiveInt = 3
    operation_timeout: Duration = Field(default=30.0, gt=0)

    @model_validator(mode="after")
    def _check_step_counts(self) -> Self:
        counts = {name: len(value.values()) for name, value in self if isinstance(value, Range)}
        if len(set(counts.values())) > 1:
            raise ValueError(f"all ranges in a scenario must have the same number of steps, got {counts}")
        return self

    def steps(self) -> list[Self]:
        ranges = {name: value.values() for name, value in self if isinstance(value, Range)}
        count = len(next(iter(ranges.values()))) if ranges else 1
        return [self.model_copy(update={name: values[i] for name, values in ranges.items()}) for i in range(count)]

    def n(self, name: str) -> int:
        """A dimension of an expanded step."""
        value = getattr(self, name)
        if not isinstance(value, int):
            raise TypeError(f"{name} is a range; expand the load into steps first")
        return value


class ClusterConfig(BaseModel):
    """The cluster to run against: a kubeconfig context, or the pod's own service account.

    Omitting both ``kubeconfig`` and ``context`` selects the in-cluster service account;
    a workstation run must always name a context (overdrive never defaults to the current one).
    """

    model_config = ConfigDict(extra="forbid")

    context: str | None = None
    namespace: str
    kubeconfig: str | None = None

    @model_validator(mode="after")
    def _check_explicit_target(self) -> Self:
        if self.context is not None and not self.context.strip():
            raise ValueError(
                "context must not be empty; set a context name, or omit context and kubeconfig "
                "to use the in-cluster service account"
            )
        if self.kubeconfig is not None and self.context is None:
            raise ValueError(
                "kubeconfig requires context; set context, or omit both to use the in-cluster service account"
            )
        if self.context is None and self.kubeconfig is None and not os.environ.get("KUBERNETES_SERVICE_HOST"):
            raise ValueError(
                "context is required outside a Kubernetes pod; omit it only for an in-cluster run "
                "(the pod's service account)"
            )
        return self


class ScenarioConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    load: dict[str, Any] = Field(default_factory=dict)


class MockExportersConfig(BaseModel):
    """How mock exporters run: many per host process, or one `jmp run` process each (the real supervisor)."""

    model_config = ConfigDict(extra="forbid")

    runtime: Literal["hosted", "process"] = "hosted"
    per_host: PositiveInt = 25


class Component(BaseModel):
    model_config = ConfigDict(extra="forbid")

    namespace: str | None = None  # defaults to the cluster namespace
    selector: str


class Components(BaseModel):
    """Where the controller and router pods run. The defaults match the operator's labels."""

    model_config = ConfigDict(extra="forbid")

    controller: Component = Component(selector="component=controller")
    router: Component = Component(selector="component=router")


class MonitoringConfig(BaseModel):
    """A Prometheus-compatible query endpoint for controller and router resource metrics."""

    model_config = ConfigDict(extra="forbid")

    url: str
    # The name of an environment variable holding a bearer token; the token never enters the artifacts.
    token_env: str | None = None
    verify_tls: bool = True
    # The spacing of the source's samples; samples further apart than twice this leave a gap.
    interval: Duration = Field(default=60.0, gt=0)


class ControllerMetricsConfig(BaseModel):
    """Scrape the controller's own metrics endpoint through the Kubernetes API pod proxy."""

    model_config = ConfigDict(extra="forbid")

    port: PositiveInt = 8080
    interval: Duration = Field(default=5.0, gt=0)


class RunConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cluster: ClusterConfig
    scenarios: dict[str, ScenarioConfig]
    mock_exporters: MockExportersConfig = Field(default_factory=MockExportersConfig)
    output: Path = Path("results")
    components: Components = Components()
    monitoring: MonitoringConfig | None = None
    controller_metrics: ControllerMetricsConfig | None = None

    @classmethod
    def load(cls, path: Path) -> Self:
        with path.open() as f:
            return cls.model_validate(yaml.safe_load(f))
