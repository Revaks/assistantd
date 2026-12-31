"""monitors.yaml models (spec §5.3): strict per-check params, thresholds and common fields."""

import ipaddress
import math
import re
from typing import Annotated, Literal, Union
from urllib.parse import urlparse

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from ..timeutil import parse_duration
from .models import ID_PATTERN


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _positive_duration(value: str) -> str:
    if parse_duration(value).total_seconds() <= 0:
        raise ValueError("expected a positive duration")
    return value


def _non_negative_duration(value: str) -> str:
    if parse_duration(value).total_seconds() < 0:
        raise ValueError("expected a non-negative duration")
    return value


def _hysteresis(value: float) -> float:
    if not math.isfinite(value) or value < 0:
        raise ValueError("expected a number >= 0")
    return value


def _absolute_path(value: str) -> str:
    if "\x00" in value:
        raise ValueError("path must not contain NUL")
    if not value.startswith("/"):
        raise ValueError("expected an absolute path")
    if len(value) > 4096:
        raise ValueError("path is too long")
    return value


_HOST_LABEL = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def _host(value: str) -> str:
    if not value or len(value) > 253:
        raise ValueError("expected a hostname or IP address")
    if any(char.isspace() or ord(char) < 32 for char in value) or value.startswith("-"):
        raise ValueError("expected a hostname or IP address")
    try:
        ipaddress.ip_address(value)
        return value
    except ValueError:
        pass
    labels = value.rstrip(".").split(".")
    if not labels or any(not _HOST_LABEL.fullmatch(label) for label in labels):
        raise ValueError("expected a hostname or IP address")
    return value


def _url(value: str) -> str:
    if any(char.isspace() or ord(char) < 32 for char in value):
        raise ValueError("expected an http(s) URL without spaces")
    try:
        parsed = urlparse(value)
    except ValueError:
        raise ValueError("expected an http(s) URL") from None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("expected an http(s) URL")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("credentials are not allowed in the URL")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("expected an http(s) URL with a valid port") from None
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("expected an http(s) URL with a valid port")
    return value


def _name(value: str) -> str:
    if not value or len(value) > 256 or any(char.isspace() or ord(char) < 32 for char in value):
        raise ValueError("expected a non-empty name without spaces or control characters")
    if value.startswith("-"):
        raise ValueError("name must not start with a dash")
    return value


def _label(value: str) -> str:
    if not value.strip() or len(value) > 256 or any(ord(char) < 32 for char in value):
        raise ValueError("expected a non-empty label without control characters")
    return value


def _peer(value: str) -> str:
    if not value or len(value) > 253 or any(char.isspace() or ord(char) < 32 for char in value):
        raise ValueError("expected a peer name or IP without spaces")
    return value


def _ups_name(value: str) -> str:
    if not value or len(value) > 256 or any(char.isspace() or ord(char) < 32 for char in value):
        raise ValueError("expected a UPS name without spaces or control characters")
    if any(char in value for char in "@:/"):
        raise ValueError("expected a UPS name without '@', ':' or '/'")
    if value.startswith("-"):
        raise ValueError("UPS name must not start with a dash")
    return value


Duration = Annotated[str, AfterValidator(_positive_duration)]
Delay = Annotated[str, AfterValidator(_non_negative_duration)]
Hysteresis = Annotated[float, AfterValidator(_hysteresis)]
MonitorId = Annotated[str, StringConstraints(pattern=ID_PATTERN)]
AbsolutePath = Annotated[str, AfterValidator(_absolute_path)]
Host = Annotated[str, AfterValidator(_host)]
HttpUrl = Annotated[str, AfterValidator(_url)]
Name = Annotated[str, AfterValidator(_name)]
Label = Annotated[str, AfterValidator(_label)]
PeerName = Annotated[str, AfterValidator(_peer)]
UpsName = Annotated[str, AfterValidator(_ups_name)]
Port = Annotated[int, Field(ge=1, le=65535)]
Status = Annotated[int, Field(ge=100, le=599)]


FiniteFloat = Annotated[float, Field(allow_inf_nan=False)]


class HigherThresholds(_Model):
    warn: FiniteFloat
    crit: FiniteFloat

    @model_validator(mode="after")
    def _order(self) -> "HigherThresholds":
        if self.warn > self.crit:
            raise ValueError("expected warn <= crit")
        return self


class LowerThresholds(_Model):
    warn: FiniteFloat
    crit: FiniteFloat

    @model_validator(mode="after")
    def _order(self) -> "LowerThresholds":
        if self.warn < self.crit:
            raise ValueError("expected warn >= crit")
        return self


class AgeThresholds(_Model):
    warn: Delay
    crit: Delay

    @model_validator(mode="after")
    def _order(self) -> "AgeThresholds":
        if parse_duration(self.warn) > parse_duration(self.crit):
            raise ValueError("expected warn <= crit")
        return self


class DiskUsageParams(_Model):
    path: AbsolutePath


class MemoryParams(_Model):
    kind: Literal["used_percent", "swap_used_percent"]


class LoadParams(_Model):
    period: Literal["1m", "5m", "15m"] = "1m"


class TemperatureParams(_Model):
    chip: Label | None = None
    sensor: Label | None = None


class SystemdFailedParams(_Model):
    scope: Literal["system", "user"] = "system"


class ServiceActiveParams(_Model):
    unit: Name
    scope: Literal["system", "user"] = "system"


class JournalErrorsParams(_Model):
    unit: Name | None = None
    scope: Literal["system", "user"] = "system"
    window: Duration = "5m"
    priority: Literal["emerg", "alert", "crit", "err", "warning", "notice", "info", "debug"] = "err"


class HttpCheckParams(_Model):
    url: HttpUrl
    expected_status: Status = 200


class TcpCheckParams(_Model):
    host: Host
    port: Port


class BatteryParams(_Model):
    pass


class FileAgeParams(_Model):
    path: AbsolutePath


class TailscaleStatusParams(_Model):
    required_peers: list[PeerName] = Field(default_factory=list)


class PingCheckParams(_Model):
    host: Host
    count: Annotated[int, Field(ge=1, le=20)] = 1
    timeout: Duration = "2s"


class UpsNutParams(_Model):
    ups: UpsName = "ups"
    host: Host = "127.0.0.1"
    port: Port | None = None


class MonitorBase(_Model):
    id: MonitorId
    interval: Duration | None = None
    timeout: Duration | None = None
    debounce: Delay = "0s"
    hysteresis: Hysteresis = 0.0
    repeat_every: Delay | None = None
    alert: bool = True


class DiskUsageMonitor(MonitorBase):
    type: Literal["disk_usage"]
    params: DiskUsageParams
    thresholds: HigherThresholds


class MemoryMonitor(MonitorBase):
    type: Literal["memory"]
    params: MemoryParams
    thresholds: HigherThresholds


class LoadMonitor(MonitorBase):
    type: Literal["load"]
    params: LoadParams = LoadParams()
    thresholds: HigherThresholds


class TemperatureMonitor(MonitorBase):
    type: Literal["temperature"]
    params: TemperatureParams = TemperatureParams()
    thresholds: HigherThresholds


class SystemdFailedMonitor(MonitorBase):
    type: Literal["systemd_failed"]
    params: SystemdFailedParams = SystemdFailedParams()
    thresholds: HigherThresholds


class ServiceActiveMonitor(MonitorBase):
    type: Literal["service_active"]
    params: ServiceActiveParams


class JournalErrorsMonitor(MonitorBase):
    type: Literal["journal_errors"]
    params: JournalErrorsParams = JournalErrorsParams()
    thresholds: HigherThresholds


class HttpCheckMonitor(MonitorBase):
    type: Literal["http_check"]
    params: HttpCheckParams


class TcpCheckMonitor(MonitorBase):
    type: Literal["tcp_check"]
    params: TcpCheckParams


class BatteryMonitor(MonitorBase):
    type: Literal["battery"]
    params: BatteryParams = BatteryParams()
    thresholds: LowerThresholds


class FileAgeMonitor(MonitorBase):
    type: Literal["file_age"]
    params: FileAgeParams
    thresholds: AgeThresholds


class TailscaleStatusMonitor(MonitorBase):
    type: Literal["tailscale_status"]
    params: TailscaleStatusParams = TailscaleStatusParams()


class PingCheckMonitor(MonitorBase):
    type: Literal["ping_check"]
    params: PingCheckParams


class UpsNutMonitor(MonitorBase):
    type: Literal["ups_nut"]
    params: UpsNutParams = UpsNutParams()
    thresholds: LowerThresholds | None = None


MonitorConfig = Annotated[
    Union[
        DiskUsageMonitor, MemoryMonitor, LoadMonitor, TemperatureMonitor, SystemdFailedMonitor,
        ServiceActiveMonitor, JournalErrorsMonitor, HttpCheckMonitor, TcpCheckMonitor, BatteryMonitor,
        FileAgeMonitor, TailscaleStatusMonitor, PingCheckMonitor, UpsNutMonitor,
    ],
    Field(discriminator="type"),
]


class MonitorsDocument(_Model):
    monitors: list[MonitorConfig] = Field(default_factory=list)


NUMERIC_TYPES = frozenset({
    "disk_usage", "memory", "load", "temperature", "systemd_failed", "journal_errors", "file_age", "battery",
    "ups_nut",
})
HIGHER_IS_WORSE = frozenset({
    "disk_usage", "memory", "load", "temperature", "systemd_failed", "journal_errors", "file_age",
})


def numeric_thresholds(monitor: object) -> tuple[float, float] | None:
    """(warn, crit) in the check's own units: seconds for file_age, numbers otherwise."""
    if monitor.type not in NUMERIC_TYPES:
        return None
    thresholds = monitor.thresholds
    if thresholds is None:
        return None
    if isinstance(thresholds, AgeThresholds):
        return parse_duration(thresholds.warn).total_seconds(), parse_duration(thresholds.crit).total_seconds()
    return float(thresholds.warn), float(thresholds.crit)


def effective_interval(monitor: object, policy: object) -> float:
    value = monitor.interval if monitor.interval is not None else policy.defaults.monitor_interval
    return parse_duration(value).total_seconds()


def effective_timeout(monitor: object, policy: object) -> float:
    value = monitor.timeout if monitor.timeout is not None else policy.defaults.monitor_timeout
    return parse_duration(value).total_seconds()


def effective_repeat_every(monitor: object, policy: object) -> float:
    value = monitor.repeat_every if monitor.repeat_every is not None else policy.defaults.monitor_repeat_every
    return parse_duration(value).total_seconds()
