"""policy.yaml, monitors.yaml, rules.yaml, jobs.yaml and secret files: loading, validation, reload (spec §5)."""

import hashlib
import json
import os
import stat
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import yaml
from pydantic import ValidationError

from ..rules.templates import job_template_errors, rule_template_errors
from ..timeutil import parse_duration, utc_now
from .jobs import JobConfig, JobsDocument
from .models import PolicyConfig
from .monitors import MonitorConfig, MonitorsDocument
from .rules import RuleConfig, RulesDocument

POLICY_FILE = "policy.yaml"
MONITORS_FILE = "monitors.yaml"
RULES_FILE = "rules.yaml"
JOBS_FILE = "jobs.yaml"
CONFIG_FILES = (POLICY_FILE, MONITORS_FILE, RULES_FILE, JOBS_FILE)
TELEGRAM_TOKEN_FILE = "secrets/telegram_token"
MIN_API_TOKEN_BYTES = 32
# Raised by the OS and by Python's own converters when configuration input is unusable
# (a NUL byte in a path, an undecodable file, a number that overflows, nesting too deep).
# Anything else is a programming error and is deliberately left to propagate.
_INPUT_ERRORS = (OSError, ValueError, OverflowError, RecursionError)


class ConfigError(Exception):
    """The configuration is invalid; `errors` names fields, files and rules, never file contents."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("; ".join(errors) or "invalid configuration")


@dataclass(frozen=True)
class ConfigSnapshot:
    config_dir: Path
    policy: PolicyConfig
    config_hash: str
    loaded_at: datetime
    # repr=False keeps the tokens out of anything that logs or stringifies a snapshot.
    api_token: str | None = field(repr=False)
    telegram_token: str | None = field(repr=False)
    monitors: tuple[MonitorConfig, ...] = ()
    rules: tuple[RuleConfig, ...] = ()
    jobs: tuple[JobConfig, ...] = ()


class ConfigLoader:
    def __init__(self, config_dir: Path, *, clock: Callable[[], datetime] = utc_now) -> None:
        self._config_dir = Path(config_dir)
        self._clock = clock
        self._snapshot: ConfigSnapshot | None = None

    @property
    def snapshot(self) -> ConfigSnapshot:
        if self._snapshot is None:
            raise RuntimeError("configuration has not been loaded")
        return self._snapshot

    def load_initial(self) -> ConfigSnapshot:
        return self.reload()

    def reload(self) -> ConfigSnapshot:
        """Validate everything first; the snapshot is replaced in one assignment or kept as it was."""
        try:
            snapshot = self._build()
        except ConfigError:
            raise
        except _INPUT_ERRORS as exc:
            # Bad input must always end in ConfigError, never in a traceback out of the daemon.
            # Only the exception type is reported: its message may quote the offending value.
            raise ConfigError(
                [f"{POLICY_FILE}: could not be validated ({type(exc).__name__})"]) from None
        self._snapshot = snapshot
        return snapshot

    def _build(self, overrides: dict[str, dict] | None = None) -> ConfigSnapshot:
        overrides = overrides or {}

        def document(filename: str) -> dict:
            return overrides[filename] if filename in overrides else _read_document(self._config_dir, filename)

        policy = _parse_policy(document(POLICY_FILE))
        monitors = _parse_monitors(document(MONITORS_FILE))
        rules = _parse_rules(document(RULES_FILE))
        jobs = _parse_jobs(document(JOBS_FILE))
        api_token, telegram_token = _validate_policy(policy, self._config_dir)
        _validate_rules(rules, policy)
        _validate_jobs(jobs, policy)
        return ConfigSnapshot(
            config_dir=self._config_dir,
            policy=policy,
            config_hash=_config_hash(policy, monitors, rules, jobs),
            loaded_at=self._clock(),
            api_token=api_token,
            telegram_token=telegram_token,
            monitors=monitors,
            rules=rules,
            jobs=jobs,
        )

    def build_candidate(self, overrides: dict[str, dict]) -> ConfigSnapshot:
        """Validate a configuration with some documents replaced, without adopting or writing it.

        Used to check a proposed edit (panel policy editor, LLM config proposal) before it is
        written: the cross-references of the whole set are validated exactly as on a reload.
        """
        try:
            return self._build(overrides)
        except ConfigError:
            raise
        except _INPUT_ERRORS as exc:
            raise ConfigError(
                [f"{POLICY_FILE}: could not be validated ({type(exc).__name__})"]) from None

    def apply_policy_document(self, document: dict) -> ConfigSnapshot:
        """Validate a new policy document, write `policy.yaml` atomically and adopt the result."""
        return self.apply_document(POLICY_FILE, document)

    def apply_document(self, filename: str, document: dict) -> ConfigSnapshot:
        """Validate a replacement document, write its file atomically and adopt the result.

        The file is replaced only after the whole candidate configuration (against the current
        other files) validates; if the reload after the write somehow still fails, the previous
        file text is restored.
        """
        if filename not in CONFIG_FILES:
            raise ConfigError([f"{filename}: not a configuration file"])
        self.build_candidate({filename: document})
        path = self._config_dir / filename
        try:
            previous = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            previous = None
        text = yaml.safe_dump(document, allow_unicode=True, sort_keys=False, default_flow_style=False)
        _write_atomic(path, text)
        try:
            return self.reload()
        except ConfigError:
            if previous is None:
                path.unlink(missing_ok=True)
            else:
                _write_atomic(path, previous)
            try:
                self.reload()
            except ConfigError:
                pass
            raise

    def document_text(self, filename: str) -> str:
        """The current text of one configuration file (for diffs); empty when the file is absent."""
        try:
            return (self._config_dir / filename).read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigError([f"{filename}: could not be read ({type(exc).__name__})"]) from None


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that refuses duplicate keys instead of silently keeping the last one."""

    _MERGE = "tag:yaml.org,2002:merge"

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict:
        seen: set[object] = set()
        for key_node, _ in node.value:
            if key_node.tag == self._MERGE:
                continue
            key = self.construct_object(key_node, deep=deep)
            try:
                if key in seen:
                    raise yaml.constructor.ConstructorError(
                        None, None, "duplicate mapping key", key_node.start_mark)
                seen.add(key)
            except TypeError:  # unhashable key: SafeLoader raises its own, clearer error
                pass
        return super().construct_mapping(node, deep=deep)


def _read_document(config_dir: Path, filename: str) -> dict:
    path = config_dir / filename
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except UnicodeDecodeError:
        raise ConfigError([f"{filename}: not valid UTF-8 text"]) from None
    except OSError as exc:
        raise ConfigError([f"{filename}: cannot be read ({exc.strerror})"]) from None
    try:
        document = yaml.load(text, Loader=_StrictLoader)
    except yaml.YAMLError as exc:
        raise ConfigError([_yaml_error(exc, filename)]) from None
    if document is None:
        return {}
    if not isinstance(document, dict):
        raise ConfigError([f"{filename}: the document must be a mapping of sections"])
    return document


def _yaml_error(exc: yaml.YAMLError, filename: str = POLICY_FILE) -> str:
    # Only the parser's own wording and position: str(exc) would quote the offending line.
    mark = getattr(exc, "context_mark", None) or getattr(exc, "problem_mark", None)
    where = f"{filename}:{mark.line + 1}:{mark.column + 1}" if mark else filename
    problem = getattr(exc, "problem", None) or getattr(exc, "reason", None) or "invalid YAML"
    return f"{where}: {problem}"


def _parse_policy(document: dict) -> PolicyConfig:
    try:
        return PolicyConfig.model_validate(document)
    except ValidationError as exc:
        raise ConfigError([
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}" for error in exc.errors()
        ]) from None


def _parse_monitors(document: dict) -> tuple[MonitorConfig, ...]:
    try:
        parsed = MonitorsDocument.model_validate(document)
    except ValidationError as exc:
        raise ConfigError([
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}" for error in exc.errors()
        ]) from None
    seen: set[str] = set()
    for index, monitor in enumerate(parsed.monitors):
        if monitor.id in seen:
            raise ConfigError([f"monitors.{index}.id: duplicate monitor id '{monitor.id}'"])
        seen.add(monitor.id)
    return tuple(parsed.monitors)


def _parse_rules(document: dict) -> tuple[RuleConfig, ...]:
    try:
        parsed = RulesDocument.model_validate(document)
    except ValidationError as exc:
        raise ConfigError([
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}" for error in exc.errors()
        ]) from None
    seen: set[str] = set()
    for index, rule in enumerate(parsed.rules):
        if rule.id in seen:
            raise ConfigError([f"rules.{index}.id: duplicate rule id '{rule.id}'"])
        seen.add(rule.id)
    return tuple(parsed.rules)


def _validate_step_refs(steps: object, policy: PolicyConfig, prefix: str, errors: list[str]) -> None:
    for step_index, step in enumerate(steps):  # type: ignore[arg-type]
        if step.tool == "run_script":
            script = policy.scripts.get(step.args.name)
            if script is None:
                errors.append(
                    f"{prefix}.steps.{step_index}.args.name: unknown script '{step.args.name}'")
            elif step.args.timeout is not None:
                if parse_duration(step.args.timeout) > parse_duration(script.timeout):
                    errors.append(
                        f"{prefix}.steps.{step_index}.args.timeout: "
                        f"must not exceed script timeout '{script.timeout}'")
        elif step.tool == "systemctl":
            args = step.args
            allowed = any(
                entry.unit == args.unit and entry.scope == args.scope and args.action in entry.actions
                for entry in policy.systemctl)
            if not allowed:
                errors.append(
                    f"{prefix}.steps.{step_index}.args: action '{args.action}' on '{args.unit}' "
                    f"(scope {args.scope}) is not allowed by policy.systemctl")


def _validate_rules(rules: tuple[RuleConfig, ...], policy: PolicyConfig) -> None:
    errors: list[str] = []
    for index, rule in enumerate(rules):
        for suffix, message in rule_template_errors(rule):
            errors.append(f"rules.{index}.{suffix}: {message}")
        _validate_step_refs(rule.steps, policy, f"rules.{index}", errors)
    if errors:
        raise ConfigError(errors)


def _validate_jobs(jobs: tuple[JobConfig, ...], policy: PolicyConfig) -> None:
    errors: list[str] = []
    for index, job in enumerate(jobs):
        for suffix, message in job_template_errors(job):
            errors.append(f"jobs.{index}.{suffix}: {message}")
        _validate_step_refs(job.steps, policy, f"jobs.{index}", errors)
    if errors:
        raise ConfigError(errors)


def _parse_jobs(document: dict) -> tuple[JobConfig, ...]:
    try:
        parsed = JobsDocument.model_validate(document)
    except ValidationError as exc:
        raise ConfigError([
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}" for error in exc.errors()
        ]) from None
    seen: set[str] = set()
    for index, job in enumerate(parsed.jobs):
        if job.id in seen:
            raise ConfigError([f"jobs.{index}.id: duplicate job id '{job.id}'"])
        seen.add(job.id)
    return tuple(parsed.jobs)


def _config_hash(
    policy: PolicyConfig, monitors: tuple[MonitorConfig, ...], rules: tuple[RuleConfig, ...],
    jobs: tuple[JobConfig, ...] = (),
) -> str:
    def part(items: object) -> str:
        return json.dumps(
            sorted((item.model_dump(mode="json") for item in items), key=lambda entry: entry["id"]),  # type: ignore[attr-defined]
            sort_keys=True, ensure_ascii=False, separators=(",", ":"))

    return hashlib.sha256(
        f"{policy.model_dump_json()}|{part(monitors)}|{part(rules)}|{part(jobs)}".encode()).hexdigest()


def _write_atomic(path: Path, text: str) -> None:
    """Replace `path` with `text` atomically: a temp file in the same directory, then os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".assistantd-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    try:                                    # best effort: the rename should survive a crash
        dir_fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        pass


def _validate_policy(policy: PolicyConfig, config_dir: Path) -> tuple[str | None, str | None]:
    errors: list[str] = []
    root = config_dir.resolve()
    for name, script in policy.scripts.items():
        label = f"scripts.{name}.path"
        target = _resolve_inside(label, script.path, root, errors)
        if target is not None and not _is_executable_file(target):
            errors.append(f"{label}: not an existing regular executable file")
    seen: set[tuple[str, str]] = set()
    for index, rule in enumerate(policy.systemctl):
        if (rule.unit, rule.scope) in seen:
            errors.append(
                f"systemctl.{index}: duplicate entry for unit '{rule.unit}' with scope '{rule.scope}'")
        seen.add((rule.unit, rule.scope))
    http = policy.network.http
    token_label = f"network.http.token_file ({http.token_file})"
    token_file = _resolve_inside("network.http.token_file", http.token_file, root, errors)
    api_token = None
    if http.enabled:
        if not http.allowed_cidrs:
            errors.append(
                "network.http.allowed_cidrs: must not be empty when network.http.enabled is true")
        if token_file is not None:
            api_token = _read_token(token_label, token_file, MIN_API_TOKEN_BYTES, errors)
    telegram_token = _read_token(
        TELEGRAM_TOKEN_FILE, root / TELEGRAM_TOKEN_FILE, 1, errors, required=False)
    if errors:
        raise ConfigError(errors)
    return api_token, telegram_token


def _resolve_inside(label: str, value: str, root: Path, errors: list[str]) -> Path | None:
    relative = Path(value)
    if relative.is_absolute():
        errors.append(f"{label}: must be a relative path inside the config directory")
        return None
    target = (root / relative).resolve()
    if target == root or not target.is_relative_to(root):
        errors.append(f"{label}: must name a file inside the config directory")
        return None
    return target


def _is_executable_file(path: Path) -> bool:
    try:
        return stat.S_ISREG(path.stat().st_mode) and os.access(path, os.X_OK)
    except OSError:
        return False


def _read_token(
    label: str, path: Path, min_bytes: int, errors: list[str], *, required: bool = True,
) -> str | None:
    try:
        mode = path.stat().st_mode
    except OSError:
        if required:
            errors.append(f"{label}: file does not exist")
        return None
    if not stat.S_ISREG(mode):
        errors.append(f"{label}: must be a regular file")
    elif mode & 0o077:
        errors.append(f"{label}: must not be accessible by group or others (expected mode 0600)")
    else:
        try:
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            errors.append(f"{label}: not readable as UTF-8 text")
        else:
            token = content.strip()
            if len(token.encode("utf-8")) < min_bytes:
                errors.append(f"{label}: token must be at least {min_bytes} bytes long")
            else:
                return token
    return None
