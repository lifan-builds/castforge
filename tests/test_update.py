# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 lifan-builds. CastForge; Section 7 attribution terms in ATTRIBUTION.md.
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.error import URLError

import pytest

from castforge import __version__
from castforge.cli import main
from castforge import update as update_mod
from castforge.update import (
    AUTO_UPDATE_LOCK_STALE_SECONDS,
    AUTO_UPDATE_RETRY_COOLDOWN_SECONDS,
    GITHUB_PYPROJECT_URL,
    PYPI_VERSION_URL,
    UPDATE_CHECK_TTL_SECONDS,
    UPDATE_FAILURE_BACKOFF_SECONDS,
    UPDATE_NOTIFY_SNOOZE_SECONDS,
    UpdateStatus,
    clear_update_check_cache,
    detect_install_kind,
    format_upgrade_command,
    get_auto_update_lock_path,
    get_update_check_cache_path,
    get_update_status,
    is_auto_update_disabled,
    is_update_check_disabled,
    mark_update_notified,
    maybe_trigger_auto_update,
    parse_version_tuple,
    run_background_auto_update,
    run_update,
)


class _FakeResponse:
    def __init__(self, body: str | bytes, status: int = 200) -> None:
        self._body = body.encode("utf-8") if isinstance(body, str) else body
        self.status = status

    def read(self) -> bytes:
        return self._body

    def getcode(self) -> int:
        return self.status

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *_exc: Any) -> None:
        return None


def _clean_update_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "CASTFORGE_NO_UPDATE_CHECK",
        "CASTFORGE_NO_AUTO_UPDATE",
        "DISABLE_AUTOUPDATER",
        "NO_UPDATE_NOTIFIER",
        "CI",
        "CASTFORGE_VERSION_CHECK_URL",
        "UV_TOOL_DIR",
        "PIPX_HOME",
    ):
        monkeypatch.delenv(var, raising=False)


def test_parse_version_tuple() -> None:
    assert parse_version_tuple(None) == (0, 0, 0)
    assert parse_version_tuple("") == (0, 0, 0)
    assert parse_version_tuple("0.2") == (0, 2, 0)
    assert parse_version_tuple("v1.2.3") == (1, 2, 3)
    assert parse_version_tuple("1.10.0") > parse_version_tuple("1.2.9")


def test_parse_remote_version_payload_formats(monkeypatch: pytest.MonkeyPatch) -> None:
    assert update_mod._parse_remote_version_payload('{"info": {"version": "0.9.0"}}') == "0.9.0"
    assert update_mod._parse_remote_version_payload('{"latest_version": "0.8.1"}') == "0.8.1"
    toml_doc = '[project]\nname = "castforge"\nversion = "0.7.5"\n'
    assert update_mod._parse_remote_version_payload(toml_doc) == "0.7.5"

    # Python 3.10 fallback when tomllib is unavailable
    monkeypatch.setattr(update_mod, "tomllib", None)
    assert update_mod._parse_remote_version_payload(toml_doc) == "0.7.5"
    assert update_mod._parse_remote_version_payload("") is None
    assert update_mod._parse_remote_version_payload("{bad json") is None


def test_cache_path_uses_home_cache_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert get_update_check_cache_path() == tmp_path / ".cache" / "castforge" / "update-check.json"


def test_is_update_check_disabled_env_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    _clean_update_env(monkeypatch)
    # PYTEST_CURRENT_TEST is set by pytest by default
    assert is_update_check_disabled() is True
    assert is_update_check_disabled(allow_in_tests=True) is False

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    assert is_update_check_disabled() is False

    for var in ("CASTFORGE_NO_UPDATE_CHECK", "NO_UPDATE_NOTIFIER", "CI"):
        monkeypatch.setenv(var, "1")
        assert is_update_check_disabled(allow_in_tests=True) is True
        monkeypatch.setenv(var, "true")
        assert is_update_check_disabled(allow_in_tests=True) is True
        monkeypatch.setenv(var, "0")
        assert is_update_check_disabled(allow_in_tests=True) is False
        monkeypatch.delenv(var)


def test_get_update_status_caches_12h_and_snoozes_24h(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_update_env(monkeypatch)
    cache_path = tmp_path / "cache" / "update-check.json"
    calls: list[tuple[str, float]] = []

    def fake_opener(req: Any, **kwargs: Any) -> _FakeResponse:
        calls.append((req.full_url, kwargs["timeout"]))
        return _FakeResponse(json.dumps({"info": {"version": "9.9.9"}}))

    now = [1000.0]
    status = get_update_status(
        repo_dir=tmp_path,
        cache_path=cache_path,
        install_kind="pip",
        allow_in_tests=True,
        opener=fake_opener,
        now_fn=lambda: now[0],
    )
    assert len(calls) == 1
    assert calls[0] == (PYPI_VERSION_URL, 1.5)
    assert status.current_version == __version__
    assert status.latest_version == "9.9.9"
    assert status.update_available is True
    assert status.should_notify is True
    assert cache_path.is_file()
    assert len(list(cache_path.parent.iterdir())) == 1  # atomic write leaves no temp files

    # Within 12h TTL: no network call
    now[0] += UPDATE_CHECK_TTL_SECONDS - 10
    status2 = get_update_status(
        repo_dir=tmp_path,
        cache_path=cache_path,
        install_kind="pip",
        allow_in_tests=True,
        opener=fake_opener,
        now_fn=lambda: now[0],
    )
    assert len(calls) == 1
    assert status2.should_notify is True

    # Mark notified -> snoozed for 24h for the same version
    mark_update_notified("9.9.9", cache_path=cache_path, now_fn=lambda: now[0])
    status3 = get_update_status(
        repo_dir=tmp_path,
        cache_path=cache_path,
        install_kind="pip",
        cached_only=True,
        now_fn=lambda: now[0] + 60,
    )
    assert status3.update_available is True
    assert status3.should_notify is False

    # After 24h snooze expires -> should_notify is True again
    status4 = get_update_status(
        repo_dir=tmp_path,
        cache_path=cache_path,
        install_kind="pip",
        cached_only=True,
        now_fn=lambda: now[0] + UPDATE_NOTIFY_SNOOZE_SECONDS + 1,
    )
    assert status4.should_notify is True

    # After 12h TTL expires -> re-fetches from network
    now[0] += 20
    get_update_status(
        repo_dir=tmp_path,
        cache_path=cache_path,
        install_kind="pip",
        allow_in_tests=True,
        opener=fake_opener,
        now_fn=lambda: now[0],
    )
    assert len(calls) == 2

    clear_update_check_cache(cache_path=cache_path)
    assert not cache_path.exists()
    clear_update_check_cache(cache_path=cache_path)  # idempotent


def test_get_update_status_falls_back_to_github_and_respects_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_update_env(monkeypatch)
    cache_path = tmp_path / "update-check.json"
    visited: list[str] = []

    def fallback_opener(req: Any, **_kwargs: Any) -> _FakeResponse:
        visited.append(req.full_url)
        if req.full_url == PYPI_VERSION_URL:
            raise URLError("pypi down")
        return _FakeResponse('[project]\nname = "castforge"\nversion = "0.9.1"\n')

    status = get_update_status(
        repo_dir=tmp_path,
        cache_path=cache_path,
        install_kind="pip",
        allow_in_tests=True,
        opener=fallback_opener,
        now_fn=lambda: 2000.0,
    )
    assert visited == [PYPI_VERSION_URL, GITHUB_PYPROJECT_URL]
    assert status.latest_version == "0.9.1"
    assert status.update_available is True

    override_url = "https://example.test/castforge-version.json"
    monkeypatch.setenv("CASTFORGE_VERSION_CHECK_URL", override_url)
    visited.clear()

    def override_opener(req: Any, **_kwargs: Any) -> _FakeResponse:
        visited.append(req.full_url)
        return _FakeResponse('{"latest_version": "0.9.2"}')

    status2 = get_update_status(
        repo_dir=tmp_path,
        cache_path=cache_path,
        install_kind="pip",
        force_refresh=True,
        allow_in_tests=True,
        opener=override_opener,
        now_fn=lambda: 3000.0,
    )
    assert visited == [override_url]
    assert status2.latest_version == "0.9.2"


def test_get_update_status_failure_backoff(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _clean_update_env(monkeypatch)
    cache_path = tmp_path / "update-check.json"
    attempts = 0

    def failing_opener(_req: Any, **_kwargs: Any) -> _FakeResponse:
        nonlocal attempts
        attempts += 1
        raise TimeoutError("timed out")

    now = [5000.0]
    s1 = get_update_status(
        repo_dir=tmp_path,
        cache_path=cache_path,
        install_kind="pip",
        allow_in_tests=True,
        opener=failing_opener,
        now_fn=lambda: now[0],
    )
    assert s1.latest_version is None
    assert attempts == 2  # PyPI + GitHub

    # Inside backoff window: zero network attempts
    now[0] += UPDATE_FAILURE_BACKOFF_SECONDS - 10
    get_update_status(
        repo_dir=tmp_path,
        cache_path=cache_path,
        install_kind="pip",
        allow_in_tests=True,
        opener=failing_opener,
        now_fn=lambda: now[0],
    )
    assert attempts == 2

    # Past backoff window: retries
    now[0] += 20
    get_update_status(
        repo_dir=tmp_path,
        cache_path=cache_path,
        install_kind="pip",
        allow_in_tests=True,
        opener=failing_opener,
        now_fn=lambda: now[0],
    )
    assert attempts == 4


def test_detect_install_kind_and_upgrade_commands(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_update_env(monkeypatch)

    git_repo = tmp_path / "repo"
    (git_repo / ".git").mkdir(parents=True)
    assert detect_install_kind(repo_dir=git_repo) == "git"

    monkeypatch.setattr(update_mod.shutil, "which", lambda name: "/usr/local/bin/uv" if name == "uv" else None)
    assert (
        format_upgrade_command(repo_dir=git_repo, install_kind="git")
        == f'git -C "{git_repo.resolve()}" pull --ff-only && uv --directory "{git_repo.resolve()}" sync'
    )

    monkeypatch.setattr(update_mod.shutil, "which", lambda _name: None)
    assert (
        format_upgrade_command(repo_dir=git_repo, install_kind="git")
        == f'git -C "{git_repo.resolve()}" pull --ff-only && pip install -e "{git_repo.resolve()}"'
    )

    assert detect_install_kind(prefix="/Users/u/.cache/uv/archive-v0/abc123") == "uvx"
    assert detect_install_kind(prefix="/Users/u/Library/Caches/uv/environments-v2/castforge-123") == "uvx"
    assert format_upgrade_command(install_kind="uvx") == "uvx --refresh castforge@latest"

    assert detect_install_kind(prefix="/Users/u/.local/share/uv/tools/castforge") == "uv_tool"
    assert format_upgrade_command(install_kind="uv_tool") == "uv tool upgrade castforge"

    assert detect_install_kind(prefix="/Users/u/.local/pipx/venvs/castforge") == "pipx"
    assert format_upgrade_command(install_kind="pipx") == "pipx upgrade castforge"

    assert detect_install_kind(prefix="/opt/homebrew/Cellar/castforge/0.1.4/libexec") == "homebrew"
    assert detect_install_kind(prefix="/usr/local/Cellar/castforge/0.1.4/libexec") == "homebrew"
    assert detect_install_kind(prefix="/home/linuxbrew/.linuxbrew/Cellar/castforge/0.1.4/libexec") == "homebrew"
    assert format_upgrade_command(install_kind="homebrew") == "brew upgrade castforge"

    assert detect_install_kind(prefix="/Users/u/project/.venv", executable="/Users/u/project/.venv/bin/python") == "pip"
    assert format_upgrade_command(install_kind="pip") == "pip install -U castforge"


def test_run_update_check_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _clean_update_env(monkeypatch)
    cache_path = tmp_path / "update-check.json"

    res = run_update(
        check_only=True,
        repo_dir=tmp_path,
        cache_path=cache_path,
        install_kind="pip",
        opener=lambda _req, **_kw: _FakeResponse('{"info": {"version": "9.0.0"}}'),
        now_fn=lambda: 1000.0,
    )
    assert res["ok"] is True
    assert res["check_only"] is True
    assert res["update_available"] is True
    assert res["latest_version"] == "9.0.0"
    assert res["upgrade_command"] == "pip install -U castforge"

    # Offline on empty cache returns ok=False
    empty_cache = tmp_path / "empty-cache.json"
    err_res = run_update(
        check_only=True,
        repo_dir=tmp_path,
        cache_path=empty_cache,
        install_kind="pip",
        opener=lambda _req, **_kw: (_ for _ in ()).throw(URLError("offline")),
        now_fn=lambda: 1000.0,
    )
    assert err_res["ok"] is False
    assert "error" in err_res


def test_run_update_uvx_refreshes_package_and_clears_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_update_env(monkeypatch)
    cache_path = tmp_path / "update-check.json"
    cache_path.write_text('{"latest_version": "9.0.0"}\n', encoding="utf-8")

    monkeypatch.setattr(update_mod.shutil, "which", lambda name: "/usr/local/bin/uvx" if name == "uvx" else None)
    calls: list[tuple[list[str], dict[str, str] | None]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((cmd, kwargs.get("env")))
        return subprocess.CompletedProcess(cmd, 0, stdout="castforge 9.0.0", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    res = run_update(check_only=False, cache_path=cache_path, install_kind="uvx")
    assert res["ok"] is True
    assert res["updated"] is True
    assert calls[0][0] == [
        "/usr/local/bin/uvx",
        "--refresh-package",
        "castforge",
        "--from",
        "castforge",
        "castforge",
        "--version",
    ]
    assert calls[0][1] is not None
    assert calls[0][1]["CASTFORGE_NO_AUTO_UPDATE"] == "1"
    assert calls[0][1]["CASTFORGE_NO_UPDATE_CHECK"] == "1"
    assert calls[0][1]["DISABLE_AUTOUPDATER"] == "1"
    assert not cache_path.exists()

    # Missing uvx executable reports clean error and preserves cache
    cache_path.write_text('{"latest_version": "9.0.0"}\n', encoding="utf-8")
    monkeypatch.setattr(update_mod.shutil, "which", lambda _name: None)
    err_res = run_update(check_only=False, cache_path=cache_path, install_kind="uvx")
    assert err_res["ok"] is False
    assert err_res["updated"] is False
    assert "uvx" in err_res["error"]
    assert cache_path.exists()


def test_run_update_homebrew_returns_action_required(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_update_env(monkeypatch)
    cache_path = tmp_path / "update-check.json"
    cache_path.write_text('{"latest_version": "9.0.0"}\n', encoding="utf-8")

    def fail_if_called(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("subprocess.run must not be called for homebrew")

    monkeypatch.setattr(subprocess, "run", fail_if_called)
    res = run_update(check_only=False, cache_path=cache_path, install_kind="homebrew")
    assert res["ok"] is True
    assert res["updated"] is False
    assert res["action_required"] is True
    assert res["upgrade_command"] == "brew upgrade castforge"
    assert not cache_path.exists()


@pytest.mark.parametrize(
    ("kind", "which_map", "expected_cmds"),
    [
        (
            "git",
            {"git": "/usr/bin/git", "uv": "/usr/local/bin/uv"},
            [
                ["/usr/bin/git", "-C", "{root}", "pull", "--ff-only"],
                ["/usr/local/bin/uv", "--directory", "{root}", "sync"],
            ],
        ),
        (
            "git",
            {"git": "/usr/bin/git"},
            [
                ["/usr/bin/git", "-C", "{root}", "pull", "--ff-only"],
                [sys.executable, "-m", "pip", "install", "-e", "{root}"],
            ],
        ),
        (
            "uv_tool",
            {"uv": "/usr/local/bin/uv"},
            [["/usr/local/bin/uv", "tool", "upgrade", "castforge"]],
        ),
        (
            "pipx",
            {"pipx": "/usr/local/bin/pipx"},
            [["/usr/local/bin/pipx", "upgrade", "castforge"]],
        ),
        (
            "pip",
            {},
            [[sys.executable, "-m", "pip", "install", "-U", "castforge"]],
        ),
    ],
)
def test_run_update_executes_matching_commands_and_clears_cache(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    kind: str,
    which_map: dict[str, str],
    expected_cmds: list[list[str]],
) -> None:
    _clean_update_env(monkeypatch)
    cache_path = tmp_path / "update-check.json"
    cache_path.write_text('{"latest_version": "9.0.0"}\n', encoding="utf-8")
    root = tmp_path / "repo"
    root.mkdir()

    monkeypatch.setattr(update_mod.shutil, "which", lambda name: which_map.get(name))
    ran: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        ran.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    res = run_update(check_only=False, repo_dir=root, cache_path=cache_path, install_kind=kind)

    expected = [[part.replace("{root}", str(root.resolve())) for part in cmd] for cmd in expected_cmds]
    assert res["ok"] is True
    assert res["updated"] is True
    assert ran == expected
    assert not cache_path.exists()


def test_run_update_git_pull_failure_keeps_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_update_env(monkeypatch)
    cache_path = tmp_path / "update-check.json"
    cache_path.write_text('{"latest_version": "9.0.0"}\n', encoding="utf-8")
    monkeypatch.setattr(update_mod.shutil, "which", lambda name: "/usr/bin/git" if name == "git" else None)

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="fatal: Not possible to fast-forward")

    monkeypatch.setattr(subprocess, "run", fake_run)
    res = run_update(check_only=False, repo_dir=tmp_path, cache_path=cache_path, install_kind="git")
    assert res["ok"] is False
    assert res["updated"] is False
    assert len(res["steps"]) == 1
    assert cache_path.exists()


def test_cli_update_subcommand_json_and_human(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        "castforge.cli.run_update",
        lambda *, check_only: {
            "ok": True,
            "check_only": check_only,
            "current_version": __version__,
            "latest_version": "9.9.9",
            "update_available": True,
            "install_kind": "pip",
            "upgrade_command": "pip install -U castforge",
            "steps": [],
        },
    )

    assert main(["update", "--check", "--json"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    data = json.loads(captured.out)
    assert data["ok"] is True
    assert data["check_only"] is True
    assert data["latest_version"] == "9.9.9"

    assert main(["update", "--check"]) == 0
    captured = capsys.readouterr()
    assert "Update available: castforge" in captured.out
    assert "pip install -U castforge" in captured.out
    assert captured.err == ""

    monkeypatch.setattr(
        "castforge.cli.run_update",
        lambda *, check_only: {
            "ok": False,
            "check_only": check_only,
            "error": "boom",
            "steps": [{"step": "pip_upgrade", "ok": False}],
        },
    )
    assert main(["update", "--json"]) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["error"] == "boom"
    assert captured.err == ""

    # Human output for uvx action_required and normal pip update
    monkeypatch.setattr(
        "castforge.cli.run_update",
        lambda *, check_only: {
            "ok": True,
            "check_only": check_only,
            "updated": False,
            "action_required": True,
            "install_kind": "uvx",
            "upgrade_command": "uvx --refresh castforge@latest",
            "message": "uvx runs in an ephemeral environment; refresh with: uvx --refresh castforge@latest",
            "steps": [],
        },
    )
    assert main(["update"]) == 0
    captured = capsys.readouterr()
    assert "uvx --refresh castforge@latest" in captured.out
    assert captured.err == ""

    monkeypatch.setattr(
        "castforge.cli.run_update",
        lambda *, check_only: {
            "ok": True,
            "check_only": check_only,
            "updated": True,
            "install_kind": "pip",
            "upgrade_command": "pip install -U castforge",
            "steps": [{"step": "pip_upgrade", "ok": True}],
        },
    )
    assert main(["update"]) == 0
    captured = capsys.readouterr()
    assert "castforge updated (pip)." in captured.out
    assert "pip_upgrade: OK" in captured.out
    assert captured.err == ""


def test_cli_tty_update_notice_prints_once_and_snoozes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _clean_update_env(monkeypatch)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(
        update_mod,
        "urlopen",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("no live network allowed")),
    )

    cache_path = tmp_path / ".cache" / "castforge" / "update-check.json"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_text(
        json.dumps(
            {
                "checked_ts": 9999999999.0,
                "checked_at": "2099-01-01T00:00:00Z",
                "latest_version": "9.9.9",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)

    show1 = tmp_path / "show1"
    assert main(["init", str(show1)]) == 0
    out1 = capsys.readouterr()
    assert "Update available: castforge" in out1.err
    assert "9.9.9" in out1.err
    assert "Update available" not in out1.out

    # Second run is snoozed by mark_update_notified
    show2 = tmp_path / "show2"
    assert main(["init", str(show2)]) == 0
    out2 = capsys.readouterr()
    assert out2.err == ""

    # Opt-out env suppresses notice even for a new un-notified version on a TTY
    cache_path.write_text(
        json.dumps(
            {
                "checked_ts": 9999999999.0,
                "checked_at": "2099-01-01T00:00:00Z",
                "latest_version": "10.0.0",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CASTFORGE_NO_UPDATE_CHECK", "1")
    show_optout = tmp_path / "show_optout"
    assert main(["init", str(show_optout)]) == 0
    assert capsys.readouterr().err == ""
    monkeypatch.delenv("CASTFORGE_NO_UPDATE_CHECK")

    # Non-TTY never prints notice even with fresh un-notified cache
    monkeypatch.setattr(sys.stderr, "isatty", lambda: False)
    show3 = tmp_path / "show3"
    assert main(["init", str(show3)]) == 0
    out3 = capsys.readouterr()
    assert out3.err == ""


def test_is_auto_update_disabled_env_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    _clean_update_env(monkeypatch)
    assert is_auto_update_disabled() is True
    assert is_auto_update_disabled(allow_in_tests=True) is False

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    assert is_auto_update_disabled() is False

    for var in (
        "CASTFORGE_NO_UPDATE_CHECK",
        "CASTFORGE_NO_AUTO_UPDATE",
        "DISABLE_AUTOUPDATER",
        "NO_UPDATE_NOTIFIER",
        "CI",
    ):
        monkeypatch.setenv(var, "1")
        assert is_auto_update_disabled(allow_in_tests=True) is True
        monkeypatch.setenv(var, "yes")
        assert is_auto_update_disabled(allow_in_tests=True) is True
        monkeypatch.setenv(var, "0")
        assert is_auto_update_disabled(allow_in_tests=True) is False
        monkeypatch.delenv(var)


def test_maybe_trigger_auto_update_skips_disallowed_envs_and_install_kinds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_update_env(monkeypatch)
    cache_path = tmp_path / "update-check.json"
    spawned: list[tuple[list[str], dict[str, Any]]] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> Any:
        spawned.append((cmd, kwargs))
        return object()

    base_status = UpdateStatus(
        current_version=__version__,
        latest_version="9.9.9",
        update_available=True,
        install_kind="pip",
        auto_update_enabled=True,
    )

    # Disabled by PYTEST_CURRENT_TEST by default
    assert (
        maybe_trigger_auto_update(
            base_status, cache_path=cache_path, prefix=tmp_path, popen=fake_popen
        )
        is False
    )

    # Disabled by opt-out env vars
    for var in ("CASTFORGE_NO_AUTO_UPDATE", "DISABLE_AUTOUPDATER", "CASTFORGE_NO_UPDATE_CHECK"):
        monkeypatch.setenv(var, "1")
        assert (
            maybe_trigger_auto_update(
                base_status,
                cache_path=cache_path,
                prefix=tmp_path,
                allow_in_tests=True,
                popen=fake_popen,
            )
            is False
        )
        monkeypatch.delenv(var)

    # Disallowed install kinds: git and homebrew
    for kind in ("git", "homebrew"):
        status = UpdateStatus(
            current_version=__version__,
            latest_version="9.9.9",
            update_available=True,
            install_kind=kind,
        )
        assert (
            maybe_trigger_auto_update(
                status,
                cache_path=cache_path,
                install_kind=kind,
                allow_in_tests=True,
                popen=fake_popen,
            )
            is False
        )

    # Disallowed when pip prefix is not writable
    ro_prefix = tmp_path / "ro-prefix"
    ro_prefix.mkdir()
    monkeypatch.setattr(update_mod.os, "access", lambda p, _m: Path(p) != ro_prefix)
    assert (
        maybe_trigger_auto_update(
            base_status,
            cache_path=cache_path,
            install_kind="pip",
            prefix=ro_prefix,
            allow_in_tests=True,
            popen=fake_popen,
        )
        is False
    )

    # Disallowed when site-packages under writable pip prefix is not writable
    sp_prefix = tmp_path / "sp-prefix"
    sp_dir = sp_prefix / "lib" / "python3.12" / "site-packages"
    sp_dir.mkdir(parents=True)
    monkeypatch.setattr(update_mod.os, "access", lambda p, _m: Path(p) != sp_dir)
    assert (
        maybe_trigger_auto_update(
            base_status,
            cache_path=cache_path,
            install_kind="pip",
            prefix=sp_prefix,
            allow_in_tests=True,
            popen=fake_popen,
        )
        is False
    )

    assert spawned == []


def test_maybe_trigger_auto_update_spawns_detached_and_enforces_6h_cooldown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_update_env(monkeypatch)
    cache_path = tmp_path / "cache" / "update-check.json"
    prefix_dir = tmp_path / "venv"
    prefix_dir.mkdir()
    spawned: list[tuple[list[str], dict[str, Any]]] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> Any:
        spawned.append((cmd, kwargs))
        return object()

    now = [10_000.0]
    status = UpdateStatus(
        current_version=__version__,
        latest_version="9.9.9",
        update_available=True,
        install_kind="pip",
        auto_update_enabled=True,
    )

    # First trigger spawns detached worker (POSIX)
    monkeypatch.setattr(update_mod.sys, "platform", "darwin")
    assert (
        maybe_trigger_auto_update(
            status,
            cache_path=cache_path,
            install_kind="pip",
            prefix=prefix_dir,
            allow_in_tests=True,
            popen=fake_popen,
            now_fn=lambda: now[0],
        )
        is True
    )
    assert len(spawned) == 1
    cmd, kwargs = spawned[0]
    assert cmd[:4] == [sys.executable, "-m", "castforge.update", "--background-apply"]
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"] is subprocess.DEVNULL
    assert kwargs["stderr"] is subprocess.DEVNULL
    assert kwargs["start_new_session"] is True
    assert kwargs["env"]["CASTFORGE_NO_AUTO_UPDATE"] == "1"
    assert kwargs["env"]["CASTFORGE_NO_UPDATE_CHECK"] == "1"
    assert kwargs["env"]["DISABLE_AUTOUPDATER"] == "1"

    cached = json.loads(cache_path.read_text(encoding="utf-8"))
    assert cached["auto_update_attempted_version"] == "9.9.9"
    assert cached["auto_update_attempted_ts"] == 10_000.0

    # Within 6h cooldown for same version -> skipped
    now[0] += AUTO_UPDATE_RETRY_COOLDOWN_SECONDS - 5
    assert (
        maybe_trigger_auto_update(
            status,
            cache_path=cache_path,
            install_kind="pip",
            prefix=prefix_dir,
            allow_in_tests=True,
            popen=fake_popen,
            now_fn=lambda: now[0],
        )
        is False
    )
    assert len(spawned) == 1

    # Past 6h cooldown -> retries (also verify Windows detached creationflags)
    now[0] += 10
    monkeypatch.setattr(update_mod.sys, "platform", "win32")
    assert (
        maybe_trigger_auto_update(
            status,
            cache_path=cache_path,
            install_kind="pip",
            prefix=prefix_dir,
            allow_in_tests=True,
            popen=fake_popen,
            now_fn=lambda: now[0],
        )
        is True
    )
    assert len(spawned) == 2
    win_kwargs = spawned[1][1]
    assert "start_new_session" not in win_kwargs
    expected_flags = (
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
    )
    assert win_kwargs["creationflags"] == expected_flags

    # Newer version bypasses previous version's cooldown
    newer_status = UpdateStatus(
        current_version=__version__,
        latest_version="10.0.0",
        update_available=True,
        install_kind="pip",
        auto_update_enabled=True,
    )
    assert (
        maybe_trigger_auto_update(
            newer_status,
            cache_path=cache_path,
            install_kind="pip",
            prefix=prefix_dir,
            allow_in_tests=True,
            popen=fake_popen,
            now_fn=lambda: now[0] + 1,
        )
        is True
    )
    assert len(spawned) == 3

    # Already auto-updated to target version -> skipped
    cached = json.loads(cache_path.read_text(encoding="utf-8"))
    cached["auto_updated_to"] = "10.0.0"
    cache_path.write_text(json.dumps(cached), encoding="utf-8")
    assert (
        maybe_trigger_auto_update(
            newer_status,
            cache_path=cache_path,
            install_kind="pip",
            prefix=prefix_dir,
            allow_in_tests=True,
            popen=fake_popen,
            now_fn=lambda: now[0] + AUTO_UPDATE_RETRY_COOLDOWN_SECONDS + 10,
        )
        is False
    )
    assert len(spawned) == 3


def test_atomic_lockfile_and_stale_recovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_update_env(monkeypatch)
    cache_path = tmp_path / "update-check.json"
    cache_path.write_text(json.dumps({"latest_version": "9.9.9"}), encoding="utf-8")
    lock_path = get_auto_update_lock_path(cache_path)
    assert lock_path == tmp_path / "auto-update.lock"

    now = [50_000.0]
    assert update_mod._acquire_auto_update_lock(lock_path, now_fn=lambda: now[0]) is True
    assert lock_path.is_file()

    # Active fresh lock blocks second acquisition and blocks background worker
    assert update_mod._acquire_auto_update_lock(lock_path, now_fn=lambda: now[0] + 60) is False

    ran: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        ran.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(update_mod.shutil, "which", lambda name: "/usr/local/bin/uv" if name == "uv" else None)

    skipped = run_background_auto_update(
        cache_path=cache_path,
        install_kind="uv_tool",
        now_fn=lambda: now[0] + 60,
    )
    assert skipped["skipped"] is True
    assert skipped["reason"] == "locked"
    assert ran == []
    assert lock_path.is_file()  # did not delete active lock

    # After 15 minutes lock is stale -> recovered, upgrade runs, lock released
    now[0] += AUTO_UPDATE_LOCK_STALE_SECONDS + 1
    res = run_background_auto_update(
        cache_path=cache_path,
        install_kind="uv_tool",
        now_fn=lambda: now[0],
    )
    assert res["ok"] is True
    assert res["updated"] is True
    assert res["auto_updated_to"] == "9.9.9"
    assert ran == [["/usr/local/bin/uv", "tool", "upgrade", "castforge"]]
    assert not lock_path.exists()


@pytest.mark.parametrize(
    ("kind", "which_map", "expected_cmd"),
    [
        (
            "uvx",
            {"uvx": "/usr/local/bin/uvx"},
            ["/usr/local/bin/uvx", "--refresh-package", "castforge", "--from", "castforge", "castforge", "--version"],
        ),
        (
            "uv_tool",
            {"uv": "/usr/local/bin/uv"},
            ["/usr/local/bin/uv", "tool", "upgrade", "castforge"],
        ),
        (
            "pipx",
            {"pipx": "/usr/local/bin/pipx"},
            ["/usr/local/bin/pipx", "upgrade", "castforge"],
        ),
        (
            "pip",
            {},
            [sys.executable, "-m", "pip", "install", "--upgrade", "--quiet", "castforge"],
        ),
    ],
)
def test_run_background_auto_update_commands_and_cache_updates(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    kind: str,
    which_map: dict[str, str],
    expected_cmd: list[str],
) -> None:
    _clean_update_env(monkeypatch)
    cache_path = tmp_path / "update-check.json"
    cache_path.write_text(
        json.dumps(
            {
                "latest_version": "9.9.9",
                "auto_update_error": "previous transient failure",
                "last_notified_version": "9.0.0",
            }
        ),
        encoding="utf-8",
    )
    prefix_dir = tmp_path / "venv"
    prefix_dir.mkdir()
    monkeypatch.setattr(update_mod.shutil, "which", lambda name: which_map.get(name))

    seen_calls: list[tuple[list[str], dict[str, str] | None]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_calls.append((cmd, kwargs.get("env")))
        return subprocess.CompletedProcess(cmd, 0, stdout="upgraded", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    res = run_background_auto_update(
        cache_path=cache_path,
        install_kind=kind,
        prefix=prefix_dir,
        now_fn=lambda: 70_000.0,
    )
    assert res["ok"] is True
    assert res["updated"] is True
    assert res["auto_updated_to"] == "9.9.9"
    assert len(seen_calls) == 1
    assert seen_calls[0][0] == expected_cmd
    assert seen_calls[0][1] is not None
    assert seen_calls[0][1]["CASTFORGE_NO_AUTO_UPDATE"] == "1"
    assert seen_calls[0][1]["CASTFORGE_NO_UPDATE_CHECK"] == "1"
    assert seen_calls[0][1]["DISABLE_AUTOUPDATER"] == "1"

    cached = json.loads(cache_path.read_text(encoding="utf-8"))
    assert cached["auto_updated_to"] == "9.9.9"
    assert "auto_update_error" not in cached
    assert cached["auto_update_attempted_version"] == "9.9.9"
    assert cached["auto_update_attempted_ts"] == 70_000.0
    assert cached["last_notified_version"] == "9.0.0"
    assert not get_auto_update_lock_path(cache_path).exists()


def test_run_background_auto_update_failure_records_error_and_backs_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_update_env(monkeypatch)
    cache_path = tmp_path / "update-check.json"
    cache_path.write_text(json.dumps({"latest_version": "9.9.9"}), encoding="utf-8")
    monkeypatch.setattr(update_mod.shutil, "which", lambda name: "/usr/local/bin/pipx" if name == "pipx" else None)

    def failing_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="network error\ndetails here")

    monkeypatch.setattr(subprocess, "run", failing_run)
    res = run_background_auto_update(
        cache_path=cache_path,
        install_kind="pipx",
        now_fn=lambda: 80_000.0,
    )
    assert res["ok"] is False
    assert res["updated"] is False
    assert not get_auto_update_lock_path(cache_path).exists()

    cached = json.loads(cache_path.read_text(encoding="utf-8"))
    assert "auto_updated_to" not in cached
    assert cached["auto_update_error"] == "network error details here"
    assert cached["auto_update_attempted_version"] == "9.9.9"
    assert cached["auto_update_attempted_ts"] == 80_000.0

    # Subsequent trigger within 6h backs off
    called = False

    def fail_popen(*_a: Any, **_kw: Any) -> Any:
        nonlocal called
        called = True
        return object()

    assert (
        maybe_trigger_auto_update(
            cache_path=cache_path,
            install_kind="pipx",
            allow_in_tests=True,
            popen=fail_popen,
            now_fn=lambda: 80_000.0 + 3600.0,
        )
        is False
    )
    assert called is False


def test_update_module_main_background_apply_entrypoint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_update_env(monkeypatch)
    cache_path = tmp_path / "update-check.json"
    cache_path.write_text(json.dumps({"latest_version": "9.9.9"}), encoding="utf-8")
    monkeypatch.setattr(update_mod.shutil, "which", lambda name: "/usr/local/bin/uv" if name == "uv" else None)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr=""),
    )

    rc = update_mod._main(
        [
            "--background-apply",
            "--cache-path",
            str(cache_path),
            "--install-kind",
            "uv_tool",
        ]
    )
    assert rc == 0
    cached = json.loads(cache_path.read_text(encoding="utf-8"))
    assert cached["auto_updated_to"] == "9.9.9"


def test_update_status_exposes_auto_update_fields_and_cli_notice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _clean_update_env(monkeypatch)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(
        update_mod,
        "urlopen",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("no live network allowed")),
    )

    cache_path = tmp_path / ".cache" / "castforge" / "update-check.json"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_text(
        json.dumps(
            {
                "checked_ts": 9999999999.0,
                "checked_at": "2099-01-01T00:00:00Z",
                "latest_version": "9.9.9",
                "auto_updated_to": "9.9.9",
            }
        ),
        encoding="utf-8",
    )

    status = get_update_status(cache_path=cache_path, install_kind="uv_tool", cached_only=True)
    payload = status.to_dict()
    assert payload["auto_update_enabled"] is True
    assert payload["auto_updated_to"] == "9.9.9"
    assert payload["should_notify"] is False

    # Git checkout reports auto_update_enabled=False
    git_status = get_update_status(cache_path=cache_path, install_kind="git", cached_only=True)
    assert git_status.auto_update_enabled is False

    # CLI shows concise background-updated notice once on TTY, skipped on non-TTY
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)

    assert main(["init", str(tmp_path / "show_bg1")]) == 0
    out1 = capsys.readouterr()
    assert "Updated castforge to v9.9.9 in the background (active on next run)." in out1.err
    assert "Update available:" not in out1.err
    assert "Updated castforge" not in out1.out

    # Second run is quiet after notice was shown
    assert main(["init", str(tmp_path / "show_bg2")]) == 0
    assert capsys.readouterr().err == ""

    # Fresh auto_updated_to is silent on non-TTY
    cache_path.write_text(
        json.dumps(
            {
                "checked_ts": 9999999999.0,
                "checked_at": "2099-01-01T00:00:00Z",
                "latest_version": "10.0.0",
                "auto_updated_to": "10.0.0",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(sys.stderr, "isatty", lambda: False)
    assert main(["init", str(tmp_path / "show_bg3")]) == 0
    assert capsys.readouterr().err == ""


def test_cli_triggers_background_auto_update_on_cached_update_available(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_update_env(monkeypatch)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(
        update_mod,
        "urlopen",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("no live network allowed")),
    )

    cache_path = tmp_path / ".cache" / "castforge" / "update-check.json"
    cache_path.parent.mkdir(parents=True)
    cache_path.write_text(
        json.dumps(
            {
                "checked_ts": 9999999999.0,
                "checked_at": "2099-01-01T00:00:00Z",
                "latest_version": "9.9.9",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(update_mod, "detect_install_kind", lambda *_a, **_kw: "uv_tool")
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)

    spawned: list[list[str]] = []

    def fake_popen(cmd: list[str], **_kwargs: Any) -> Any:
        spawned.append(cmd)
        return object()

    monkeypatch.setattr(update_mod.subprocess, "Popen", fake_popen)

    assert main(["init", str(tmp_path / "show_trigger")]) == 0
    assert spawned == [[sys.executable, "-m", "castforge.update", "--background-apply"]]
