### Task 2: Policy config models and loader

**Files:**
- Create: `src/assistantd/config/__init__.py`, `src/assistantd/config/models.py`, `src/assistantd/config/loader.py`, `tests/test_config.py`

**Interfaces:**
- Consumes: `timeutil.utc_now`, `timeutil.parse_duration`
- Produces:
  - pydantic models in `models.py`: `TelegramConfig`, `DesktopConfig`, `HttpConfig`, `TailscaleConfig`, `NetworkConfig`, `ScriptSandboxConfig`, `ScriptConfig`, `SystemctlRuleConfig`, `DefaultsConfig`, `RetentionConfig`, `LlmConfig`, `PolicyConfig`
  - `loader.ConfigError(Exception)` with attribute `errors: list[str]`
  - `loader.ConfigSnapshot` frozen dataclass: `config_dir: Path`, `policy: PolicyConfig`, `config_hash: str`, `loaded_at: datetime`, `api_token: str | None`, `telegram_token: str | None`
  - `loader.ConfigLoader(config_dir: Path, *, clock: Callable[[], datetime] = utc_now)` with `snapshot` property, `load_initial() -> ConfigSnapshot`, `reload() -> ConfigSnapshot`

- [ ] **Step 1: Write failing tests**

```python
# tests/test_config.py
import os, pytest
from assistantd.config.loader import ConfigError, ConfigLoader

def write(path, text, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    os.chmod(path, mode)

def test_missing_policy_uses_defaults(tmp_path):
    snap = ConfigLoader(tmp_path).load_initial()
    assert snap.policy.network.http.enabled is False
    assert snap.policy.desktop.enabled is True
    assert len(snap.config_hash) == 64 and snap.api_token is None

def test_unknown_field_rejected(tmp_path):
    write(tmp_path / "policy.yaml", "desktop:\n  bogus: 1\n")
    with pytest.raises(ConfigError) as exc:
        ConfigLoader(tmp_path).load_initial()
    assert "desktop" in " ".join(exc.value.errors)

def test_http_enabled_requires_valid_token_file(tmp_path):
    write(tmp_path / "policy.yaml", "network:\n  http:\n    enabled: true\n")
    with pytest.raises(ConfigError):
        ConfigLoader(tmp_path).load_initial()
    tok = "t" * 48
    write(tmp_path / "secrets/api_token", tok + "\n", 0o644)
    with pytest.raises(ConfigError):
        ConfigLoader(tmp_path).load_initial()
    os.chmod(tmp_path / "secrets/api_token", 0o600)
    snap = ConfigLoader(tmp_path).load_initial()
    assert snap.api_token == tok

def test_script_path_escape_and_non_executable_rejected(tmp_path):
    write(tmp_path / "scripts/ok.sh", "#!/bin/sh\n", 0o755)
    write(tmp_path / "policy.yaml", "scripts:\n  ok:\n    path: scripts/ok.sh\n")
    assert "ok" in ConfigLoader(tmp_path).load_initial().policy.scripts
    write(tmp_path / "policy.yaml", "scripts:\n  bad:\n    path: ../evil.sh\n")
    with pytest.raises(ConfigError):
        ConfigLoader(tmp_path).load_initial()
    write(tmp_path / "scripts/noexec.sh", "#!/bin/sh\n", 0o644)
    write(tmp_path / "policy.yaml", "scripts:\n  bad:\n    path: scripts/noexec.sh\n")
    with pytest.raises(ConfigError):
        ConfigLoader(tmp_path).load_initial()

def test_reload_invalid_keeps_snapshot_and_valid_updates(tmp_path):
    loader = ConfigLoader(tmp_path)
    first = loader.load_initial()
    write(tmp_path / "policy.yaml", "desktop:\n  bogus: 1\n")
    with pytest.raises(ConfigError):
        loader.reload()
    assert loader.snapshot == first
    write(tmp_path / "policy.yaml", "desktop:\n  enabled: false\n")
    second = loader.reload()
    assert second.policy.desktop.enabled is False and second.config_hash != first.config_hash
```

```python
def test_config_error_does_not_include_api_token(tmp_path):
    tok = "Z" * 40
    write(tmp_path / "secrets/api_token", tok + "\n", 0o644)
    write(tmp_path / "policy.yaml", "network:\n  http:\n    enabled: true\n")
    with pytest.raises(ConfigError) as exc:
        ConfigLoader(tmp_path).load_initial()
    assert tok not in " ".join(exc.value.errors)

def test_http_enabled_requires_nonempty_cidrs(tmp_path):
    write(tmp_path / "secrets/api_token", "t" * 48, 0o600)
    write(tmp_path / "policy.yaml", "network:\n  http:\n    enabled: true\n    allowed_cidrs: []\n")
    with pytest.raises(ConfigError):
        ConfigLoader(tmp_path).load_initial()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `.venv/bin/pytest tests/test_config.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'assistantd.config'`.

- [ ] **Step 3: Implement models and loader**

All models use `ConfigDict(extra="forbid", frozen=True)`. Defaults exactly from spec §5.2. Validators:
- Duration fields (`ScriptConfig.timeout`, all `DefaultsConfig` duration strings, `LlmConfig.timeout`) validate through `parse_duration`.
- `HttpConfig.allowed_cidrs`: each validated with `ipaddress.ip_network(value, strict=False)`; `port` 1–65535.
- `TelegramConfig.allowed_user_ids`: `min_length=1`.
- `SystemctlRuleConfig.actions`: non-empty list of `Literal["start", "stop", "restart"]`; `scope: Literal["system", "user"] = "system"`.

Loader:
- Missing `policy.yaml` on `load_initial()` yields default `PolicyConfig`; YAML parse errors become `ConfigError` with `file:line` when available.
- pydantic `ValidationError` transformed into `ConfigError` lines `"<loc>: <msg>"` (never echo file contents or tokens).
- Post-validation `_validate_policy(policy, config_dir) -> tuple[str | None, str | None]` (api_token, telegram_token):
  - each `scripts.<name>.path`: relative path, resolved path must stay inside `config_dir.resolve()`, be a regular executable file;
  - duplicate `(unit, scope)` in `systemctl` rejected;
  - if `network.http.enabled` and `allowed_cidrs` is empty → `ConfigError`;
  - `network.http.token_file`: relative, inside config dir; if `http.enabled` the file must exist, have mode with `mode & 0o077 == 0`, and `len(content.strip().encode()) >= 32`; return stripped token; error messages mention path/permissions/size only, never content;
  - `secrets/telegram_token`: if it exists, validate mode `mode & 0o077 == 0` and non-empty stripped content, return it; if missing return `None`;
  - API token is validated even when HTTP is disabled only for path safety (file may be absent).
- `config_hash = hashlib.sha256(policy.model_dump_json().encode()).hexdigest()`.
- `reload()` keeps previous snapshot on any error; `load_initial()` sets snapshot on success.

- [ ] **Step 4: Run tests to verify they pass**

Run: `.venv/bin/pytest tests/test_config.py -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add src/assistantd/config tests/test_config.py
git commit -m "feat: add policy config models and validated loader"
```
