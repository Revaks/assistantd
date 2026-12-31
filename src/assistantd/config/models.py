"""policy.yaml models (spec §5.2): unknown fields are rejected, values are immutable."""

import ipaddress
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

from ..timeutil import parse_duration

ID_PATTERN = r"^[a-z][a-z0-9_-]{1,63}$"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


MAX_DURATION_SECONDS = 10 * 366 * 86400       # ten years: large enough for schedules, safe for datetimes


def _checked_duration(value: str) -> float:
    seconds = parse_duration(value).total_seconds()
    if seconds > MAX_DURATION_SECONDS:
        raise ValueError("duration is too large")
    return seconds


def _duration(value: str) -> str:
    _checked_duration(value)
    return value


def _cidr(value: str) -> str:
    try:
        return str(ipaddress.ip_network(value, strict=False))
    except ValueError:
        raise ValueError("expected a CIDR network such as 10.0.0.0/8") from None


def _positive_duration(value: str) -> str:
    if _checked_duration(value) <= 0:
        raise ValueError("expected a positive duration")
    return value


def _bounded_duration(min_seconds: int, max_seconds: int):
    def check(value: str) -> str:
        seconds = parse_duration(value).total_seconds()
        if not min_seconds <= seconds <= max_seconds:
            raise ValueError(f"expected a duration from {min_seconds}s to {max_seconds}s")
        return value

    return check


Duration = Annotated[str, AfterValidator(_duration)]
PositiveDuration = Annotated[str, AfterValidator(_positive_duration)]
ShellTimeout = Annotated[str, AfterValidator(_bounded_duration(1, 600))]
Cidr = Annotated[str, AfterValidator(_cidr)]
Port = Annotated[int, Field(ge=1, le=65535)]
ScriptId = Annotated[str, StringConstraints(pattern=ID_PATTERN)]


class ManualShellConfig(_Model):
    enabled: bool = False
    timeout: ShellTimeout = "60s"
    max_output: int = Field(default=4096, ge=64, le=65536)


class ManualOtpConfig(_Model):
    enabled: bool = False


class ManualConfig(_Model):
    confirm: bool = True
    otp: ManualOtpConfig = ManualOtpConfig()
    shell: ManualShellConfig = ManualShellConfig()


class TelegramConfig(_Model):
    allowed_user_ids: Annotated[list[int], Field(min_length=1)]
    manual: ManualConfig = ManualConfig()


class DesktopConfig(_Model):
    enabled: bool = True


class HttpConfig(_Model):
    enabled: bool = False
    bind: str = "127.0.0.1"
    port: Port = 8787
    allowed_cidrs: list[Cidr] = Field(
        default_factory=lambda: ["127.0.0.1/32", "100.64.0.0/10", "192.168.0.0/16"])
    token_file: str = "secrets/api_token"


class TailscaleConfig(_Model):
    bin: str = "tailscale"


class NetworkConfig(_Model):
    http: HttpConfig = HttpConfig()
    tailscale: TailscaleConfig = TailscaleConfig()


class ScriptSandboxConfig(_Model):
    read_write_paths: list[str] = Field(default_factory=list)
    memory_max: str | None = None
    cpu_quota: str | None = None


class ScriptConfig(_Model):
    path: str
    timeout: Duration = "120s"
    sandbox: ScriptSandboxConfig = ScriptSandboxConfig()


class SystemctlRuleConfig(_Model):
    unit: str
    actions: Annotated[list[Literal["start", "stop", "restart"]], Field(min_length=1)]
    scope: Literal["system", "user"] = "system"
    sudo: bool = False


class DefaultsConfig(_Model):
    run_script_timeout: Duration = "120s"
    systemctl_timeout: PositiveDuration = "30s"
    chain_timeout: PositiveDuration = "10m"
    step_max_output_bytes: int = Field(default=65536, ge=1)
    monitor_max_consecutive_errors: int = Field(default=3, ge=1)
    monitor_repeat_every: Duration = "6h"
    monitor_interval: PositiveDuration = "60s"
    monitor_timeout: PositiveDuration = "5s"
    rule_max_runs: int = Field(default=5, ge=1)
    rule_per: PositiveDuration = "1h"
    rule_max_consecutive_failures: int = Field(default=3, ge=1)
    confirmation_timeout: PositiveDuration = "10m"
    job_misfire_grace: Duration = "2m"
    job_max_catch_up: int = 10
    dry_run: bool = False
    llm_confirm_mutating: bool = True


class RetentionConfig(_Model):
    events_days: int = Field(default=30, ge=0)
    runs_days: int = Field(default=90, ge=0)
    audit_days: int = Field(default=180, ge=0)
    outbox_sent_days: int = Field(default=7, ge=0)
    processed_messages_days: int = Field(default=7, ge=0)


class LlmConfig(_Model):
    enabled: bool = False
    base_url: str = "http://127.0.0.1:11434"
    model: str = "qwen2.5:7b-instruct"
    timeout: Duration = "30s"
    think: bool | None = Field(default=None, strict=True)
    num_ctx: int | None = Field(default=None, strict=True, ge=1024, le=131072)
    num_predict: int | None = Field(default=None, strict=True, ge=1, le=32768)
    max_tool_calls_per_request: int = 8
    confirm_mutating: bool = True


class PolicyConfig(_Model):
    telegram: TelegramConfig | None = None
    desktop: DesktopConfig = DesktopConfig()
    network: NetworkConfig = NetworkConfig()
    scripts: dict[ScriptId, ScriptConfig] = Field(default_factory=dict)
    systemctl: list[SystemctlRuleConfig] = Field(default_factory=list)
    defaults: DefaultsConfig = DefaultsConfig()
    retention: RetentionConfig = RetentionConfig()
    llm: LlmConfig = LlmConfig()
