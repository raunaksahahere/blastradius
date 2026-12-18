"""The workload file: what your application does while the migration runs."""

from pathlib import Path
from typing import Annotated, Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from blastradius.errors import BlastRadiusError
from blastradius.sqlsplit import split_statements

NonNegative = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Query(_Model):
    name: str
    sql: str
    pool: str = "app"
    rate_per_sec: NonNegative = 0
    """Average rate of randomly timed (Poisson) arrivals."""
    at_ms: list[Annotated[float, Field(allow_inf_nan=False)]] = []
    """Arrivals at exact times relative to the migration start; may be negative."""
    duration_ms: NonNegative | None = None
    """Measured on the shadow database when omitted."""
    distribution: Literal["fixed", "exponential"] = "fixed"

    @field_validator("sql")
    @classmethod
    def _single_statement(cls, sql: str) -> str:
        try:
            statements = split_statements(sql)
        except BlastRadiusError as error:
            raise ValueError(str(error)) from error
        if len(statements) != 1:
            raise ValueError(f"expected exactly one statement, found {len(statements)}")
        return statements[0]

    @model_validator(mode="after")
    def _arrives(self) -> Self:
        if not self.rate_per_sec and not self.at_ms:
            raise ValueError(f"query '{self.name}' needs rate_per_sec or at_ms")
        return self


class Workload(_Model):
    pools: dict[str, Annotated[int, Field(ge=1)]]
    """Connection pools and their sizes."""
    queries: Annotated[list[Query], Field(min_length=1)]
    slo_ms: NonNegative = 250
    """Extra latency above this counts as an impacted request."""
    horizon_ms: NonNegative = 30_000
    """How long traffic continues after the migration starts."""
    warmup_ms: NonNegative | None = None
    """Traffic before it starts. Defaults to long enough to reach steady state."""

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        names = [q.name for q in self.queries]
        if len(set(names)) != len(names):
            raise ValueError("query names must be unique")
        for query in self.queries:
            if query.pool not in self.pools:
                raise ValueError(f"query '{query.name}' uses undefined pool '{query.pool}'")
        return self


def load_workload(path: Path) -> Workload:
    try:
        return Workload.model_validate(yaml.safe_load(path.read_text()))
    except OSError as error:
        raise BlastRadiusError(f"cannot read {path}: {error.strerror}") from error
    except (yaml.YAMLError, ValidationError) as error:
        raise BlastRadiusError(f"{path}: {error}") from error
