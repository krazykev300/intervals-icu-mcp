"""`intervals-icu-mcp admin set-oauth`: hidden prompt, checks, safe output (backlog 8.13)."""

from __future__ import annotations

import argparse
import stat
import sys
from pathlib import Path

import pytest

from intervals_icu_mcp import admin, server
from intervals_icu_mcp.admin import AdminError, check_secret, fingerprint

SECRET = "0123456789abcdef0123456789abcdef"
OTHER = "fedcba9876543210fedcba9876543210"


def _args(**overrides) -> argparse.Namespace:
    values = {"unit": admin.DEFAULT_UNIT, "env_file": None, "client_id": None}
    values.update(overrides)
    return argparse.Namespace(**values)


def _env(tmp_path: Path, text: str) -> Path:
    path = tmp_path / ".env"
    path.write_text(text)
    path.chmod(0o644)
    return path


class TestCheckSecret:
    def test_accepts_32_hex(self):
        assert check_secret(f"  {SECRET}\n", None) == SECRET

    @pytest.mark.parametrize(
        ("value", "needle"),
        [
            ("", "No secret entered"),
            (SECRET * 3, "pasted 3 times"),
            (SECRET * 2, "pasted 2 times"),
            (SECRET[:31], "got 31 hex characters"),
            (SECRET[:31] + "z", "not all hex"),
            ("/home/me/intervals-icu-mcp/.env", "not all hex"),
        ],
    )
    def test_refuses_without_echoing_the_value(self, value, needle):
        with pytest.raises(AdminError) as err:
            check_secret(value, None)
        assert needle in str(err.value)
        if value:
            assert value not in str(err.value)
            assert SECRET not in str(err.value)

    def test_refuses_the_current_secret(self):
        with pytest.raises(AdminError, match="Nothing to change") as err:
            check_secret(SECRET, SECRET)
        assert SECRET not in str(err.value)
        assert fingerprint(SECRET) in str(err.value)

    def test_fingerprint_is_short_and_one_way(self):
        assert fingerprint(SECRET).startswith("sha256:")
        assert len(fingerprint(SECRET)) == len("sha256:") + 12
        assert fingerprint(SECRET) != fingerprint(OTHER)
        assert SECRET not in fingerprint(SECRET)


class TestUnitEnvFile:
    @staticmethod
    def _systemd(load_state: str, files: str):
        calls: list[list[str]] = []

        def run(command: list[str]) -> str:
            calls.append(command)
            return load_state if "--property=LoadState" in command else files

        return run, calls

    def test_reads_the_exact_unit(self):
        run, calls = self._systemd("loaded\n", "/srv/icu/.env (ignore_errors=no)\n")
        assert admin.unit_env_file("intervals-icu.service", run) == Path("/srv/icu/.env")
        assert all(call[-1] == "intervals-icu.service" for call in calls)

    def test_missing_unit_names_it_and_asks_for_a_path(self):
        run, _ = self._systemd("not-found", "")
        with pytest.raises(AdminError, match=r"No systemd unit named intervals-icu.service"):
            admin.unit_env_file("intervals-icu.service", run)

    def test_no_or_several_env_files_are_refused(self):
        run, _ = self._systemd("loaded", "")
        with pytest.raises(AdminError, match="no EnvironmentFile"):
            admin.unit_env_file("intervals-icu.service", run)
        run, _ = self._systemd("loaded", "/a/.env (ignore_errors=no)\n/b/.env (ignore_errors=yes)")
        with pytest.raises(AdminError, match="2 EnvironmentFiles"):
            admin.unit_env_file("intervals-icu.service", run)

    def test_no_systemctl_asks_for_a_path(self):
        def run(command: list[str]) -> str:
            raise FileNotFoundError("systemctl")

        with pytest.raises(AdminError, match="--env-file"):
            admin.unit_env_file("intervals-icu.service", run)


class TestWriteEnvValues:
    def test_replaces_appends_and_keeps_other_lines(self, tmp_path):
        path = _env(
            tmp_path,
            "# host\nINTERVALS_ICU_API_KEY=abc\nexport INTERVALS_ICU_OAUTH_CLIENT_SECRET=old\n",
        )
        admin.write_env_values(path, {admin.SECRET_KEY: SECRET, admin.CLIENT_ID_KEY: "123"})
        assert path.read_text() == (
            "# host\n"
            "INTERVALS_ICU_API_KEY=abc\n"
            f"INTERVALS_ICU_OAUTH_CLIENT_SECRET={SECRET}\n"
            "INTERVALS_ICU_OAUTH_CLIENT_ID=123\n"
        )
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert [p.name for p in tmp_path.iterdir()] == [".env"]


class TestSetOauth:
    def _run(self, path: Path, entered: str, **overrides):
        output: list[str] = []
        code = admin.set_oauth(
            _args(env_file=str(path), **overrides),
            prompt=lambda _label: entered,
            is_tty=lambda: True,
            out=output.append,
        )
        return code, "\n".join(output)

    def test_first_set_writes_and_prints_only_a_fingerprint(self, tmp_path):
        path = _env(tmp_path, "INTERVALS_ICU_API_KEY=abc\n")
        code, output = self._run(path, SECRET, client_id="4242")

        assert code == 0
        assert f"INTERVALS_ICU_OAUTH_CLIENT_SECRET={SECRET}" in path.read_text()
        assert "INTERVALS_ICU_OAUTH_CLIENT_ID=4242" in path.read_text()
        assert SECRET not in output
        assert fingerprint(SECRET) in output
        assert "Current secret: not set" in output
        assert "systemctl restart intervals-icu.service" in output
        assert "signs every athlete out" not in output

    def test_rotation_without_jwt_key_warns_about_sign_outs(self, tmp_path):
        path = _env(tmp_path, f"INTERVALS_ICU_OAUTH_CLIENT_SECRET={OTHER}\n")
        code, output = self._run(path, SECRET)

        assert code == 0
        assert fingerprint(OTHER) in output and OTHER not in output
        assert "signs every athlete out" in output

    def test_rotation_with_jwt_key_does_not_warn(self, tmp_path):
        path = _env(
            tmp_path,
            f"INTERVALS_ICU_OAUTH_CLIENT_SECRET={OTHER}\nINTERVALS_ICU_OAUTH_JWT_KEY=k\n",
        )
        _code, output = self._run(path, SECRET)
        assert "signs every athlete out" not in output

    def test_bad_secret_leaves_the_file_untouched(self, tmp_path):
        before = f"INTERVALS_ICU_OAUTH_CLIENT_SECRET={OTHER}\n"
        path = _env(tmp_path, before)
        with pytest.raises(AdminError):
            self._run(path, SECRET * 3)
        assert path.read_text() == before

    def test_refuses_without_a_terminal(self, tmp_path):
        path = _env(tmp_path, "")
        asked: list[str] = []
        with pytest.raises(AdminError, match="hidden prompt"):
            admin.set_oauth(
                _args(env_file=str(path)),
                prompt=lambda label: asked.append(label) or SECRET,
                is_tty=lambda: False,
                out=lambda _line: None,
            )
        assert asked == []

    def test_missing_env_file_is_not_created(self, tmp_path):
        with pytest.raises(AdminError, match="does not exist"):
            self._run(tmp_path / "nope.env", SECRET)
        assert not (tmp_path / "nope.env").exists()

    def test_client_id_with_spaces_is_refused_before_prompting(self, tmp_path):
        path = _env(tmp_path, "")
        with pytest.raises(AdminError, match="--client-id"):
            self._run(path, SECRET, client_id="12 34")


class TestCli:
    def test_errors_go_to_stderr_without_the_secret(self, tmp_path, monkeypatch, capsys):
        path = _env(tmp_path, "")
        real_set_oauth = admin.set_oauth

        def pasted_three_times(args):
            return real_set_oauth(args, prompt=lambda _l: SECRET * 3, is_tty=lambda: True)

        monkeypatch.setattr(admin, "set_oauth", pasted_three_times)
        code = admin.main(["set-oauth", "--env-file", str(path)])

        captured = capsys.readouterr()
        assert code == 1
        assert "pasted 3 times" in captured.err
        assert SECRET not in captured.err + captured.out

    def test_server_entry_point_dispatches_admin(self, monkeypatch):
        seen: list[list[str]] = []
        monkeypatch.setattr(admin, "main", lambda argv: seen.append(argv) or 0)
        monkeypatch.setattr(sys, "argv", ["intervals-icu-mcp", "admin", "set-oauth", "--help"])
        with pytest.raises(SystemExit) as exit_info:
            server.main()
        assert exit_info.value.code == 0
        assert seen == [["set-oauth", "--help"]]
