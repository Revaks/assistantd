"""jobs.yaml models (spec §5.5): named step chains with cron/interval/at schedules."""

from datetime import UTC, datetime
from typing import Annotated, Literal, Union

from croniter import CroniterBadCronError, croniter
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from ..timeutil import parse_duration
from .models import ID_PATTERN, PositiveDuration
from .rules import RuleStep, step_name


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


JobId = Annotated[str, StringConstraints(pattern=ID_PATTERN)]


def _cron(value: str) -> str:
    """A five-field cron expression (minute hour day-of-month month day-of-week), spec §5.5."""
    if len(value.split()) != 5:
        raise ValueError("expected a five-field cron expression such as '0 3 * * *'")
    try:
        croniter(value, datetime.now(UTC))
    except (CroniterBadCronError, ValueError, OverflowError):
        raise ValueError("invalid cron expression") from None
    return value


CronSchedule = Annotated[str, AfterValidator(_cron)]


def _timezone(value: str) -> str:
    if value == "system":
        return value
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"unknown timezone '{value}'") from None
    return value


class EverySchedule(_Model):
    every: PositiveDuration


class AtSchedule(_Model):
    at: str

    @field_validator("at")
    @classmethod
    def _iso8601(cls, value: str) -> str:
        try:
            datetime.fromisoformat(value)
        except ValueError:
            raise ValueError("expected an ISO 8601 timestamp") from None
        return value


JobSchedule = Annotated[Union[CronSchedule, EverySchedule, AtSchedule], Field()]


class JobConfig(_Model):
    id: JobId
    enabled: bool = True
    schedule: JobSchedule
    timezone: Annotated[str, AfterValidator(_timezone)] = "system"
    misfire: Literal["skip", "run_once", "catch_up_all"] = "run_once"
    timeout: PositiveDuration | None = None
    notify_on_failure: bool = True
    steps: Annotated[list[RuleStep], Field(min_length=1, max_length=20)]

    @model_validator(mode="after")
    def _unique_step_names(self) -> "JobConfig":
        names = [step_name(step, index) for index, step in enumerate(self.steps)]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ValueError(f"duplicate step name '{duplicates[0]}'")
        return self


class JobsDocument(_Model):
    jobs: list[JobConfig] = Field(default_factory=list)


def effective_job_timeout(job: JobConfig, policy: object) -> float:
    value = job.timeout if job.timeout is not None else policy.defaults.chain_timeout  # type: ignore[attr-defined]
    return parse_duration(value).total_seconds()
