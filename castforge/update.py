# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 lifan-builds. CastForge; Section 7 attribution terms in ATTRIBUTION.md.
"""Cached update checks, install-kind detection, and self-update helpers."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import certifi

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10 fallback
    tomllib = None  # type: ignore[assignment]

from castforge import __version__

PYPI_VERSION_URL = "https://pypi.org/pypi/castforge/json"
GITHUB_PYPROJECT_URL = "https://raw.githubusercontent.com/lifan-builds/castforge/main/pyproject.toml"
USER_AGENT = f"castforge/{__version__}"
REPO_ROOT = Path(__file__).resolve().parent.parent

UPDATE_CHECK_TTL_SECONDS: float = 43200.0
UPDATE_FAILURE_BACKOFF_SECONDS: float = 1800.0
UPDATE_NOTIFY_SNOOZE_SECONDS: float = 86400.0
UPDATE_CHECK_TIMEOUT_SECONDS: float = 1.5
AUTO_UPDATE_RETRY_COOLDOWN_SECONDS: float = 21600.0
AUTO_UPDATE_LOCK_STALE_SECONDS: float = 900.0

_AUTO_UPDATE_TRIGGER_LOCK = threading.Lock()


@dataclass(frozen=True, slots=True)
class UpdateStatus:
    """Snapshot of CastForge version freshness and upgrade instructions."""

    current_version: str
    checked_at: str | None = None
    latest_version: str | None = None
    update_available: bool = False
    should_notify: bool = False
    install_kind: str = "pip"
    upgrade_command: str = "pip install -U castforge"
    auto_update_enabled: bool = False
    auto_updated_to: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def get_update_check_cache_path() -> Path:
    return Path.home() / ".cache" / "castforge" / "update-check.json"


def get_auto_update_lock_path(cache_path: Path | None = None) -> Path:
    return (cache_path or get_update_check_cache_path()).with_name("auto-update.lock")


def parse_version_tuple(raw: str | None) -> tuple[int, ...]:
    if not raw:
        return (0, 0, 0)
    nums = [int(x) for x in re.findall(r"\d+", raw)]
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums)


def _normalize_path(value: str | Path) -> str:
    return str(value).replace("\\", "/").lower()


def detect_install_kind(
    repo_dir: Path | None = None,
    *,
    executable: str | None = None,
    prefix: str | None = None,
) -> str:
    if repo_dir is not None:
        if (repo_dir.resolve() / ".git").exists():
            return "git"
    elif executable is None and prefix is None and (REPO_ROOT / ".git").exists():
        return "git"

    candidates = [
        _normalize_path(p)
        for p in (prefix or sys.prefix, executable or sys.executable)
        if p
    ]

    for path in candidates:
        if "/uv/" in path and any(tag in path for tag in ("archive-v", "environments-v", "ephemeral")):
            return "uvx"
        if "/uvx/" in path:
            return "uvx"

    uv_tool_dir = os.environ.get("UV_TOOL_DIR", "").strip()
    uv_tool_prefix = _normalize_path(uv_tool_dir).rstrip("/") + "/" if uv_tool_dir else ""
    for path in candidates:
        if "/uv/tools/" in path or (uv_tool_prefix and path.startswith(uv_tool_prefix)):
            return "uv_tool"

    pipx_home = os.environ.get("PIPX_HOME", "").strip()
    pipx_prefix = _normalize_path(pipx_home).rstrip("/") + "/venvs/" if pipx_home else ""
    for path in candidates:
        if "/pipx/venvs/" in path or (pipx_prefix and path.startswith(pipx_prefix)):
            return "pipx"

    for path in candidates:
        if "/opt/homebrew/" in path or "/usr/local/cellar/" in path or "linuxbrew" in path:
            return "homebrew"

    return "pip"


def format_upgrade_command(
    repo_dir: Path | None = None,
    *,
    install_kind: str | None = None,
) -> str:
    kind = install_kind or detect_install_kind(repo_dir)
    if kind == "uvx":
        return "uvx --refresh castforge@latest"
    if kind == "uv_tool":
        return "uv tool upgrade castforge"
    if kind == "pipx":
        return "pipx upgrade castforge"
    if kind == "homebrew":
        return "brew upgrade castforge"
    if kind == "git":
        root = (repo_dir or REPO_ROOT).resolve()
        if shutil.which("uv"):
            return f'git -C "{root}" pull --ff-only && uv --directory "{root}" sync'
        return f'git -C "{root}" pull --ff-only && pip install -e "{root}"'
    return "pip install -U castforge"


def _truthy_env(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes"}


def is_update_check_disabled(*, allow_in_tests: bool = False) -> bool:
    if (
        _truthy_env("CASTFORGE_NO_UPDATE_CHECK")
        or _truthy_env("NO_UPDATE_NOTIFIER")
        or _truthy_env("CI")
    ):
        return True
    return not allow_in_tests and bool(os.environ.get("PYTEST_CURRENT_TEST"))


def is_auto_update_disabled(*, allow_in_tests: bool = False) -> bool:
    return (
        is_update_check_disabled(allow_in_tests=allow_in_tests)
        or _truthy_env("CASTFORGE_NO_AUTO_UPDATE")
        or _truthy_env("DISABLE_AUTOUPDATER")
    )


def _is_pip_prefix_writable(prefix: str | Path | None = None) -> bool:
    prefix_path = Path(prefix) if prefix is not None else Path(sys.prefix)
    if not prefix_path.exists() or not os.access(prefix_path, os.W_OK):
        return False

    if prefix is None:
        if sys.prefix == sys.base_prefix:
            stdlib_dir = sysconfig.get_path("stdlib")
            if stdlib_dir and (Path(stdlib_dir) / "EXTERNALLY-MANAGED").is_file():
                return False
        purelib = sysconfig.get_path("purelib")
        if purelib:
            purelib_path = Path(purelib)
            if purelib_path.exists() and not os.access(purelib_path, os.W_OK):
                return False
    else:
        if (prefix_path / "EXTERNALLY-MANAGED").is_file():
            return False
        for site_dir in (
            prefix_path / "Lib" / "site-packages",
            *prefix_path.glob("lib/python*/site-packages"),
        ):
            if site_dir.exists() and not os.access(site_dir, os.W_OK):
                return False
    return True


def _is_install_kind_auto_updatable(
    install_kind: str,
    *,
    prefix: str | Path | None = None,
) -> bool:
    if install_kind in {"uvx", "uv_tool", "pipx"}:
        return True
    if install_kind == "pip":
        return _is_pip_prefix_writable(prefix)
    return False


def _auto_update_child_env() -> dict[str, str]:
    return {
        **os.environ,
        "CASTFORGE_NO_AUTO_UPDATE": "1",
        "CASTFORGE_NO_UPDATE_CHECK": "1",
        "DISABLE_AUTOUPDATER": "1",
    }


def _truncate_error(text: str, *, limit: int = 200) -> str:
    collapsed = " ".join(text.strip().split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 3] + "..."


def _candidate_version_urls() -> list[str]:
    override = os.environ.get("CASTFORGE_VERSION_CHECK_URL", "").strip()
    if override:
        return [override]
    return [PYPI_VERSION_URL, GITHUB_PYPROJECT_URL]


def _extract_pyproject_version(text: str) -> str | None:
    if tomllib is not None:
        try:
            parsed = tomllib.loads(text)
        except ValueError:
            return None
        proj = parsed.get("project") if isinstance(parsed, dict) else None
        if not isinstance(proj, dict):
            return None
        ver = str(proj.get("version") or "").strip()
        return ver or None

    in_project = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            in_project = stripped == "[project]"
            continue
        if in_project:
            match = re.match(r'^version\s*=\s*["\']([^"\']+)["\']', stripped)
            if match:
                return match.group(1).strip() or None
    return None


def _parse_remote_version_payload(text: str) -> str | None:
    stripped = text.strip()
    if not stripped:
        return None
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
        except ValueError:
            data = None
        if isinstance(data, dict):
            info = data.get("info")
            if isinstance(info, dict):
                pypi_ver = str(info.get("version") or "").strip()
                if pypi_ver:
                    return pypi_ver
            direct_ver = str(data.get("latest_version") or data.get("version") or "").strip()
            if direct_ver:
                return direct_ver
        return None
    return _extract_pyproject_version(stripped)


def _read_update_cache_file(cache_path: Path) -> dict[str, Any]:
    if not cache_path.is_file():
        return {}
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_update_cache_file(cache_path: Path, data: dict[str, Any]) -> None:
    tmp_path: Path | None = None
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", dir=cache_path.parent, delete=False, encoding="utf-8"
        ) as tmp:
            tmp_path = Path(tmp.name)
            json.dump(data, tmp, indent=2, ensure_ascii=False)
            tmp.write("\n")
        tmp_path.replace(cache_path)
    except OSError:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _fetch_remote_version(
    *,
    opener: Callable[..., Any] | None = None,
    timeout: float = UPDATE_CHECK_TIMEOUT_SECONDS,
) -> str | None:
    effective_opener = opener or urlopen
    ssl_context = ssl.create_default_context(cafile=certifi.where()) if opener is None else None
    for url in _candidate_version_urls():
        request = Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/json, text/plain;q=0.9",
            },
        )
        kwargs: dict[str, Any] = {"timeout": timeout}
        if ssl_context is not None:
            kwargs["context"] = ssl_context
        try:
            with effective_opener(request, **kwargs) as response:
                status = getattr(response, "status", response.getcode())
                if status is not None and int(status) >= 400:
                    continue
                raw_bytes = response.read()
        except (HTTPError, URLError, TimeoutError, OSError, ValueError):
            continue
        body = raw_bytes.decode("utf-8", errors="replace") if isinstance(raw_bytes, bytes) else str(raw_bytes)
        parsed = _parse_remote_version_payload(body)
        if parsed is not None:
            return parsed
    return None


def _build_update_status_from_cache(
    cache_data: dict[str, Any],
    *,
    repo_dir: Path | None,
    install_kind: str | None,
    now_ts: float,
    allow_in_tests: bool = False,
) -> UpdateStatus:
    kind = install_kind or detect_install_kind(repo_dir)
    upgrade_cmd = format_upgrade_command(repo_dir, install_kind=kind)
    latest_ver = str(cache_data.get("latest_version") or "").strip() or None
    checked_at = str(cache_data.get("checked_at") or "").strip() or None

    update_available = bool(
        latest_ver and parse_version_tuple(latest_ver) > parse_version_tuple(__version__)
    )

    raw_auto_updated = str(cache_data.get("auto_updated_to") or "").strip() or None
    auto_updated_to = (
        raw_auto_updated
        if raw_auto_updated
        and parse_version_tuple(raw_auto_updated) > parse_version_tuple(__version__)
        else None
    )

    auto_update_enabled = (
        not is_auto_update_disabled(allow_in_tests=allow_in_tests)
        and _is_install_kind_auto_updatable(kind)
    )

    last_notified_ver = str(cache_data.get("last_notified_version") or "").strip()
    last_notified_ts = float(cache_data.get("last_notified_ts") or 0.0)
    if update_available and latest_ver and auto_updated_to is None:
        should_notify = (
            last_notified_ver != latest_ver
            or (now_ts - last_notified_ts) >= UPDATE_NOTIFY_SNOOZE_SECONDS
        )
    else:
        should_notify = False

    return UpdateStatus(
        current_version=__version__,
        checked_at=checked_at,
        latest_version=latest_ver,
        update_available=update_available,
        should_notify=should_notify,
        install_kind=kind,
        upgrade_command=upgrade_cmd,
        auto_update_enabled=auto_update_enabled,
        auto_updated_to=auto_updated_to,
    )


def get_update_status(
    *,
    repo_dir: Path | None = None,
    cache_path: Path | None = None,
    install_kind: str | None = None,
    cached_only: bool = False,
    force_refresh: bool = False,
    allow_in_tests: bool = False,
    opener: Callable[..., Any] | None = None,
    now_fn: Callable[[], float] = time.time,
) -> UpdateStatus:
    """Return cached or freshly checked CastForge version freshness."""
    now_ts = now_fn()
    eff_cache_path = cache_path or get_update_check_cache_path()
    cached = _read_update_cache_file(eff_cache_path)

    checked_ts = float(cached.get("checked_ts") or 0.0)
    failed_ts = float(cached.get("failed_ts") or 0.0)
    cache_fresh = checked_ts > 0 and (now_ts - checked_ts) < UPDATE_CHECK_TTL_SECONDS
    in_backoff = failed_ts > 0 and (now_ts - failed_ts) < UPDATE_FAILURE_BACKOFF_SECONDS

    if not force_refresh and (
        cached_only
        or is_update_check_disabled(allow_in_tests=allow_in_tests)
        or cache_fresh
        or in_backoff
    ):
        return _build_update_status_from_cache(
            cached,
            repo_dir=repo_dir,
            install_kind=install_kind,
            now_ts=now_ts,
            allow_in_tests=allow_in_tests,
        )

    fetched = _fetch_remote_version(opener=opener)
    if fetched is not None:
        iso_now = datetime.fromtimestamp(now_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        updated_cache = {
            **cached,
            "checked_ts": now_ts,
            "checked_at": iso_now,
            "failed_ts": 0.0,
            "latest_version": fetched,
        }
        _write_update_cache_file(eff_cache_path, updated_cache)
        return _build_update_status_from_cache(
            updated_cache,
            repo_dir=repo_dir,
            install_kind=install_kind,
            now_ts=now_ts,
            allow_in_tests=allow_in_tests,
        )

    _write_update_cache_file(eff_cache_path, {**cached, "failed_ts": now_ts})
    return _build_update_status_from_cache(
        cached,
        repo_dir=repo_dir,
        install_kind=install_kind,
        now_ts=now_ts,
        allow_in_tests=allow_in_tests,
    )


def mark_update_notified(
    latest_version: str,
    *,
    cache_path: Path | None = None,
    now_fn: Callable[[], float] = time.time,
) -> None:
    eff_cache_path = cache_path or get_update_check_cache_path()
    cached = _read_update_cache_file(eff_cache_path)
    cached["last_notified_version"] = latest_version
    cached["last_notified_ts"] = now_fn()
    _write_update_cache_file(eff_cache_path, cached)


def should_notify_auto_updated(
    auto_updated_to: str,
    *,
    cache_path: Path | None = None,
) -> bool:
    if parse_version_tuple(auto_updated_to) <= parse_version_tuple(__version__):
        return False
    eff_cache_path = cache_path or get_update_check_cache_path()
    cached = _read_update_cache_file(eff_cache_path)
    return str(cached.get("auto_update_notified_version") or "").strip() != auto_updated_to


def mark_auto_update_notified(
    auto_updated_to: str,
    *,
    cache_path: Path | None = None,
    now_fn: Callable[[], float] = time.time,
) -> None:
    eff_cache_path = cache_path or get_update_check_cache_path()
    cached = _read_update_cache_file(eff_cache_path)
    cached["auto_update_notified_version"] = auto_updated_to
    cached["last_notified_version"] = auto_updated_to
    cached["last_notified_ts"] = now_fn()
    _write_update_cache_file(eff_cache_path, cached)


def clear_update_check_cache(*, cache_path: Path | None = None) -> None:
    (cache_path or get_update_check_cache_path()).unlink(missing_ok=True)


def _is_auto_update_lock_stale(lock_path: Path, *, now_ts: float) -> bool:
    try:
        mtime = lock_path.stat().st_mtime
    except OSError:
        return False
    return (now_ts - mtime) >= AUTO_UPDATE_LOCK_STALE_SECONDS


def _is_auto_update_lock_active(lock_path: Path, *, now_ts: float) -> bool:
    if not lock_path.exists():
        return False
    return not _is_auto_update_lock_stale(lock_path, now_ts=now_ts)


def _acquire_auto_update_lock(
    lock_path: Path,
    *,
    now_fn: Callable[[], float] = time.time,
) -> bool:
    now_ts = now_fn()
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False

    for attempt in range(2):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if attempt == 0 and _is_auto_update_lock_stale(lock_path, now_ts=now_ts):
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    return False
                continue
            return False
        except OSError:
            return False

        try:
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        finally:
            os.close(fd)
        try:
            os.utime(lock_path, (now_ts, now_ts))
        except OSError:
            pass
        return True
    return False


def _release_auto_update_lock(lock_path: Path) -> None:
    try:
        lock_path.unlink(missing_ok=True)
    except OSError:
        pass


def _run_step(
    step: str,
    cmd: list[str],
    *,
    timeout: int = 300,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    try:
        kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "check": False,
            "timeout": timeout,
        }
        if env is not None:
            kwargs["env"] = env
        proc = subprocess.run(cmd, **kwargs)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "step": step,
            "command": cmd,
            "ok": False,
            "stdout": "",
            "stderr": str(exc),
        }
    return {
        "step": step,
        "command": cmd,
        "ok": proc.returncode == 0,
        "stdout": proc.stdout.strip()[-400:],
        "stderr": proc.stderr.strip()[-400:],
    }


def _build_background_upgrade_command(install_kind: str) -> tuple[str, list[str] | None, str | None]:
    if install_kind == "uvx":
        uvx_exe = shutil.which("uvx")
        if not uvx_exe:
            return ("uvx_refresh", None, "`uvx` executable not found on PATH.")
        return (
            "uvx_refresh",
            [uvx_exe, "--refresh-package", "castforge", "--from", "castforge", "castforge", "--version"],
            None,
        )
    if install_kind == "uv_tool":
        uv_exe = shutil.which("uv")
        if not uv_exe:
            return ("uv_tool_upgrade", None, "`uv` executable not found on PATH.")
        return ("uv_tool_upgrade", [uv_exe, "tool", "upgrade", "castforge"], None)
    if install_kind == "pipx":
        pipx_exe = shutil.which("pipx")
        if not pipx_exe:
            return ("pipx_upgrade", None, "`pipx` executable not found on PATH.")
        return ("pipx_upgrade", [pipx_exe, "upgrade", "castforge"], None)
    if install_kind == "pip":
        return (
            "pip_upgrade",
            [sys.executable, "-m", "pip", "install", "--upgrade", "--quiet", "castforge"],
            None,
        )
    return ("unsupported", None, f"Auto-update is not supported for install kind: {install_kind}")


def maybe_trigger_auto_update(
    status: UpdateStatus | None = None,
    *,
    repo_dir: Path | None = None,
    cache_path: Path | None = None,
    install_kind: str | None = None,
    prefix: str | Path | None = None,
    executable: str | None = None,
    allow_in_tests: bool = False,
    popen: Callable[..., Any] | None = None,
    now_fn: Callable[[], float] = time.time,
) -> bool:
    """Spawn a detached background auto-updater when an update is available and allowed."""
    if is_auto_update_disabled(allow_in_tests=allow_in_tests):
        return False

    eff_cache_path = cache_path or get_update_check_cache_path()
    eff_status = status or get_update_status(
        repo_dir=repo_dir,
        cache_path=eff_cache_path,
        install_kind=install_kind,
        cached_only=True,
        allow_in_tests=allow_in_tests,
        now_fn=now_fn,
    )
    if not eff_status.update_available or not eff_status.latest_version:
        return False

    kind = install_kind or eff_status.install_kind or detect_install_kind(
        repo_dir, executable=executable, prefix=str(prefix) if prefix is not None else None
    )
    if not _is_install_kind_auto_updatable(kind, prefix=prefix):
        return False

    target_version = eff_status.latest_version
    lock_path = get_auto_update_lock_path(eff_cache_path)

    with _AUTO_UPDATE_TRIGGER_LOCK:
        now_ts = now_fn()
        cached = _read_update_cache_file(eff_cache_path)

        already_updated = str(cached.get("auto_updated_to") or "").strip()
        if already_updated and parse_version_tuple(already_updated) >= parse_version_tuple(target_version):
            return False

        attempted_ver = str(cached.get("auto_update_attempted_version") or "").strip()
        attempted_ts = float(cached.get("auto_update_attempted_ts") or 0.0)
        if (
            attempted_ver == target_version
            and attempted_ts > 0
            and (now_ts - attempted_ts) < AUTO_UPDATE_RETRY_COOLDOWN_SECONDS
        ):
            return False

        if _is_auto_update_lock_active(lock_path, now_ts=now_ts):
            return False

        cached["auto_update_attempted_version"] = target_version
        cached["auto_update_attempted_ts"] = now_ts
        _write_update_cache_file(eff_cache_path, cached)

        cmd = [sys.executable, "-m", "castforge.update", "--background-apply"]
        if cache_path is not None:
            cmd.extend(["--cache-path", str(eff_cache_path)])
        if install_kind is not None:
            cmd.extend(["--install-kind", kind])

        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "env": _auto_update_child_env(),
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            )
        else:
            popen_kwargs["start_new_session"] = True

        launcher = popen or subprocess.Popen
        try:
            launcher(cmd, **popen_kwargs)
        except OSError as exc:
            cached["auto_update_error"] = _truncate_error(str(exc))
            _write_update_cache_file(eff_cache_path, cached)
            return False
        return True


def run_background_auto_update(
    *,
    repo_dir: Path | None = None,
    cache_path: Path | None = None,
    install_kind: str | None = None,
    target_version: str | None = None,
    prefix: str | Path | None = None,
    executable: str | None = None,
    now_fn: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Execute the install-appropriate upgrade in a detached background worker."""
    eff_cache_path = cache_path or get_update_check_cache_path()
    kind = install_kind or detect_install_kind(
        repo_dir, executable=executable, prefix=str(prefix) if prefix is not None else None
    )
    if not _is_install_kind_auto_updatable(kind, prefix=prefix):
        return {
            "ok": False,
            "updated": False,
            "skipped": True,
            "install_kind": kind,
            "reason": "unsupported_install_kind",
        }

    lock_path = get_auto_update_lock_path(eff_cache_path)
    if not _acquire_auto_update_lock(lock_path, now_fn=now_fn):
        return {
            "ok": False,
            "updated": False,
            "skipped": True,
            "install_kind": kind,
            "reason": "locked",
        }

    try:
        now_ts = now_fn()
        cached = _read_update_cache_file(eff_cache_path)
        resolved_target = (
            (target_version or "").strip()
            or str(cached.get("latest_version") or "").strip()
            or None
        )
        if not resolved_target or parse_version_tuple(resolved_target) <= parse_version_tuple(__version__):
            return {
                "ok": True,
                "updated": False,
                "skipped": True,
                "install_kind": kind,
                "reason": "up_to_date",
            }

        step_name, cmd, cmd_error = _build_background_upgrade_command(kind)
        if cmd is None:
            err = _truncate_error(cmd_error or f"{step_name} unavailable.")
            fresh = _read_update_cache_file(eff_cache_path)
            fresh["auto_update_attempted_version"] = resolved_target
            fresh["auto_update_attempted_ts"] = now_ts
            fresh["auto_update_error"] = err
            _write_update_cache_file(eff_cache_path, fresh)
            return {
                "ok": False,
                "updated": False,
                "install_kind": kind,
                "target_version": resolved_target,
                "error": err,
            }

        step = _run_step(step_name, cmd, env=_auto_update_child_env())
        fresh = _read_update_cache_file(eff_cache_path)
        fresh["auto_update_attempted_version"] = resolved_target
        fresh["auto_update_attempted_ts"] = now_ts
        if step["ok"]:
            fresh["auto_updated_to"] = resolved_target
            fresh.pop("auto_update_error", None)
            _write_update_cache_file(eff_cache_path, fresh)
            return {
                "ok": True,
                "updated": True,
                "install_kind": kind,
                "auto_updated_to": resolved_target,
                "step": step,
            }

        err = _truncate_error(step["stderr"] or f"{step_name} failed.")
        fresh["auto_update_error"] = err
        _write_update_cache_file(eff_cache_path, fresh)
        return {
            "ok": False,
            "updated": False,
            "install_kind": kind,
            "target_version": resolved_target,
            "error": err,
            "step": step,
        }
    finally:
        _release_auto_update_lock(lock_path)


def run_update(
    *,
    check_only: bool = False,
    repo_dir: Path | None = None,
    cache_path: Path | None = None,
    install_kind: str | None = None,
    opener: Callable[..., Any] | None = None,
    now_fn: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Check for updates or execute the install-appropriate upgrade command."""
    kind = install_kind or detect_install_kind(repo_dir)
    upgrade_cmd = format_upgrade_command(repo_dir, install_kind=kind)

    if check_only:
        status = get_update_status(
            repo_dir=repo_dir,
            cache_path=cache_path,
            install_kind=kind,
            force_refresh=True,
            allow_in_tests=True,
            opener=opener,
            now_fn=now_fn,
        )
        ok = status.latest_version is not None
        payload: dict[str, Any] = {
            "ok": ok,
            "check_only": True,
            **status.to_dict(),
            "steps": [],
        }
        if not ok:
            payload["error"] = "Failed to check remote version (PyPI and GitHub unreachable)."
        return payload

    steps: list[dict[str, Any]] = []
    if kind == "uvx":
        uvx_exe = shutil.which("uvx")
        if not uvx_exe:
            return {
                "ok": False,
                "check_only": False,
                "updated": False,
                "current_version": __version__,
                "install_kind": kind,
                "upgrade_command": upgrade_cmd,
                "steps": steps,
                "error": "`uvx` executable not found on PATH.",
            }
        step = _run_step(
            "uvx_refresh",
            [uvx_exe, "--refresh-package", "castforge", "--from", "castforge", "castforge", "--version"],
            env=_auto_update_child_env(),
        )
        steps.append(step)
        if not step["ok"]:
            return {
                "ok": False,
                "check_only": False,
                "updated": False,
                "current_version": __version__,
                "install_kind": kind,
                "upgrade_command": upgrade_cmd,
                "steps": steps,
                "error": step["stderr"] or "uvx refresh failed.",
            }
    elif kind == "homebrew":
        clear_update_check_cache(cache_path=cache_path)
        return {
            "ok": True,
            "check_only": False,
            "updated": False,
            "action_required": True,
            "current_version": __version__,
            "install_kind": kind,
            "upgrade_command": upgrade_cmd,
            "message": f"Homebrew manages this install; upgrade with: {upgrade_cmd}",
            "steps": steps,
        }
    elif kind == "git":
        root = (repo_dir or REPO_ROOT).resolve()
        git_exe = shutil.which("git")
        if not git_exe:
            return {
                "ok": False,
                "check_only": False,
                "updated": False,
                "current_version": __version__,
                "install_kind": kind,
                "upgrade_command": upgrade_cmd,
                "steps": steps,
                "error": "`git` executable not found on PATH.",
            }
        pull_step = _run_step("git_pull", [git_exe, "-C", str(root), "pull", "--ff-only"], timeout=120)
        steps.append(pull_step)
        if not pull_step["ok"]:
            return {
                "ok": False,
                "check_only": False,
                "updated": False,
                "current_version": __version__,
                "install_kind": kind,
                "upgrade_command": upgrade_cmd,
                "steps": steps,
                "error": "git pull --ff-only failed; commit or stash local changes and retry.",
            }

        uv_exe = shutil.which("uv")
        if uv_exe:
            sync_step = _run_step("uv_sync", [uv_exe, "--directory", str(root), "sync"])
        else:
            sync_step = _run_step("pip_install", [sys.executable, "-m", "pip", "install", "-e", str(root)])
        steps.append(sync_step)
        if not sync_step["ok"]:
            return {
                "ok": False,
                "check_only": False,
                "updated": False,
                "current_version": __version__,
                "install_kind": kind,
                "upgrade_command": upgrade_cmd,
                "steps": steps,
                "error": f"{sync_step['step']} failed.",
            }
    elif kind == "uv_tool":
        uv_exe = shutil.which("uv")
        if not uv_exe:
            return {
                "ok": False,
                "check_only": False,
                "updated": False,
                "current_version": __version__,
                "install_kind": kind,
                "upgrade_command": upgrade_cmd,
                "steps": steps,
                "error": "`uv` executable not found on PATH.",
            }
        step = _run_step("uv_tool_upgrade", [uv_exe, "tool", "upgrade", "castforge"])
        steps.append(step)
        if not step["ok"]:
            return {
                "ok": False,
                "check_only": False,
                "updated": False,
                "current_version": __version__,
                "install_kind": kind,
                "upgrade_command": upgrade_cmd,
                "steps": steps,
                "error": step["stderr"] or "uv tool upgrade castforge failed.",
            }
    elif kind == "pipx":
        pipx_exe = shutil.which("pipx")
        if not pipx_exe:
            return {
                "ok": False,
                "check_only": False,
                "updated": False,
                "current_version": __version__,
                "install_kind": kind,
                "upgrade_command": upgrade_cmd,
                "steps": steps,
                "error": "`pipx` executable not found on PATH.",
            }
        step = _run_step("pipx_upgrade", [pipx_exe, "upgrade", "castforge"])
        steps.append(step)
        if not step["ok"]:
            return {
                "ok": False,
                "check_only": False,
                "updated": False,
                "current_version": __version__,
                "install_kind": kind,
                "upgrade_command": upgrade_cmd,
                "steps": steps,
                "error": step["stderr"] or "pipx upgrade castforge failed.",
            }
    else:
        step = _run_step("pip_upgrade", [sys.executable, "-m", "pip", "install", "-U", "castforge"])
        steps.append(step)
        if not step["ok"]:
            return {
                "ok": False,
                "check_only": False,
                "updated": False,
                "current_version": __version__,
                "install_kind": kind,
                "upgrade_command": upgrade_cmd,
                "steps": steps,
                "error": step["stderr"] or "pip install -U castforge failed.",
            }

    clear_update_check_cache(cache_path=cache_path)
    return {
        "ok": True,
        "check_only": False,
        "updated": True,
        "current_version": __version__,
        "install_kind": kind,
        "upgrade_command": upgrade_cmd,
        "steps": steps,
    }


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m castforge.update")
    parser.add_argument(
        "--background-apply",
        action="store_true",
        help="apply a pending CastForge update in the background",
    )
    parser.add_argument("--cache-path", type=Path, default=None)
    parser.add_argument("--install-kind", default=None)
    parser.add_argument("--target-version", default=None)
    args = parser.parse_args(argv)
    if args.background_apply:
        result = run_background_auto_update(
            cache_path=args.cache_path,
            install_kind=args.install_kind,
            target_version=args.target_version,
        )
        return 0 if result.get("ok") or result.get("skipped") else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
