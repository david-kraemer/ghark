"""Offline tests for the ghark Typer CLI (serve, setup, doctor)."""

import contextlib
import json
import os
import pathlib
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from typer.testing import CliRunner

import ghark.cli
import ghark.wake


class CliDispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.runner = CliRunner()

    def test_default_invocation_calls_server_main(self) -> None:
        with mock.patch("ghark.server.main") as server_main:
            result = self.runner.invoke(ghark.cli.app, [])
        self.assertEqual(result.exit_code, 0, result.output)
        server_main.assert_called_once_with()

    def test_serve_subcommand_calls_server_main(self) -> None:
        with mock.patch("ghark.server.main") as server_main:
            result = self.runner.invoke(ghark.cli.app, ["serve"])
        self.assertEqual(result.exit_code, 0, result.output)
        server_main.assert_called_once_with()

    def test_help_does_not_start_server(self) -> None:
        with mock.patch("ghark.server.main") as server_main:
            result = self.runner.invoke(ghark.cli.app, ["--help"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("setup", result.output)
        self.assertIn("doctor", result.output)
        self.assertIn("serve", result.output)
        server_main.assert_not_called()

    def test_cli_import_does_not_eagerly_load_http_or_mcp_stack(self) -> None:
        script = (
            "import sys, ghark.cli; "
            "forbidden = {'httpx', 'pydantic', 'graphql_query', 'mcp', "
            "'ghark.server', 'ghark.gh', 'ghark.gh.client'}; "
            "loaded = sorted(forbidden.intersection(sys.modules)); "
            "assert not loaded, loaded"
        )
        subprocess.run([sys.executable, "-c", script], check=True, timeout=30)


class SetupCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.runner = CliRunner()

    def test_install_hooks_fresh_and_idempotent(self) -> None:
        settings_path = self.root / ".claude" / "settings.json"
        bin_dir = self.root / "bin"

        first = ghark.cli.install_hooks(settings_path, bin_dir=bin_dir)
        first_text = settings_path.read_text(encoding="utf-8")
        second = ghark.cli.install_hooks(settings_path, bin_dir=bin_dir)
        second_text = settings_path.read_text(encoding="utf-8")

        self.assertEqual(first, second)
        self.assertEqual(first_text, second_text)
        hooks = first["hooks"]
        self.assertEqual(
            hooks["PreToolUse"],
            [
                {
                    "matcher": "Bash",
                    "hooks": [
                        {
                            "type": "command",
                            "if": "Bash(gh *)",
                            "command": str(bin_dir / "ghark-hook-signature"),
                            "timeout": 30,
                        }
                    ],
                }
            ],
        )
        self.assertEqual(
            hooks["SessionStart"],
            [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"{bin_dir / 'ghark-hook-wake'} 86400",
                            "asyncRewake": True,
                            "timeout": 86400,
                        }
                    ]
                }
            ],
        )
        self.assertEqual(
            hooks["PostToolUse"],
            [
                {
                    "matcher": "mcp__ghark__pending_events",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"{bin_dir / 'ghark-hook-wake'} 86400",
                            "asyncRewake": True,
                            "timeout": 86400,
                        }
                    ],
                },
                {
                    "matcher": "Bash",
                    "hooks": [
                        {
                            "type": "command",
                            "if": "Bash(gh *)",
                            "command": str(bin_dir / "ghark-hook-subscribe"),
                            "timeout": 30,
                        }
                    ],
                },
            ],
        )

    def test_install_hooks_upgrades_legacy_uv_and_preserves_unrelated_entries(
        self,
    ) -> None:
        settings_path = self.root / "settings.json"
        existing = {
            "theme": "dark",
            "permissions": {"allow": ["Bash(git status)"]},
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "Bash",
                        "hooks": [
                            {
                                "type": "command",
                                "if": "Bash(gh *)",
                                "command": (
                                    "uv run --directory /old ghark-hook-signature"
                                ),
                                "timeout": 30,
                            },
                            {
                                "type": "command",
                                "command": "/usr/local/bin/custom-bash-guard",
                                "timeout": 10,
                            },
                        ],
                    }
                ],
                "SessionStart": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": (
                                    "uv run --quiet --directory /old "
                                    "ghark-hook-wake 86400"
                                ),
                                "asyncRewake": True,
                                "timeout": 86400,
                            }
                        ]
                    }
                ],
                "PostToolUse": [
                    {
                        "matcher": "mcp__ghark__pending_events",
                        "hooks": [
                            {
                                "type": "command",
                                "command": (
                                    "uv run --quiet --directory /old "
                                    "ghark-hook-wake 86400"
                                ),
                                "asyncRewake": True,
                                "timeout": 86400,
                            }
                        ],
                    },
                    {
                        "matcher": "Bash",
                        "hooks": [
                            {
                                "type": "command",
                                "if": "Bash(gh *)",
                                "command": (
                                    "uv run --directory /old ghark-hook-subscribe"
                                ),
                                "timeout": 30,
                            }
                        ],
                    },
                    {
                        "matcher": "Edit",
                        "hooks": [
                            {"type": "command", "command": "ruff check", "timeout": 15}
                        ],
                    },
                ],
                "Stop": [
                    {"hooks": [{"type": "command", "command": "notify-done"}]},
                ],
            },
        }
        settings_path.write_text(json.dumps(existing, indent=2), encoding="utf-8")

        updated = ghark.cli.install_hooks(
            settings_path, bin_dir=self.root / "venv/bin", timeout=3600
        )

        self.assertEqual(updated["theme"], "dark")
        self.assertEqual(updated["permissions"], {"allow": ["Bash(git status)"]})
        self.assertEqual(updated["hooks"]["Stop"], existing["hooks"]["Stop"])
        # Custom Bash hook preserved; legacy uv ghark hook replaced.
        pre = updated["hooks"]["PreToolUse"]
        self.assertEqual(len(pre), 2)
        self.assertEqual(
            pre[0]["hooks"][0]["command"], "/usr/local/bin/custom-bash-guard"
        )
        self.assertNotIn("uv run", pre[1]["hooks"][0]["command"])
        # Custom Edit hook preserved; both legacy PostToolUse ghark hooks replaced.
        post = updated["hooks"]["PostToolUse"]
        self.assertEqual(len(post), 3)
        self.assertEqual(post[0]["matcher"], "Edit")
        self.assertTrue(post[1]["hooks"][0]["command"].endswith("ghark-hook-wake 3600"))
        self.assertEqual(post[1]["hooks"][0]["timeout"], 3600)
        # SessionStart legacy uv hook replaced, not duplicated.
        self.assertEqual(len(updated["hooks"]["SessionStart"]), 1)
        self.assertNotIn(
            "uv run", updated["hooks"]["SessionStart"][0]["hooks"][0]["command"]
        )

    def test_install_hooks_quotes_paths_with_spaces(self) -> None:
        settings_path = self.root / "settings.json"
        spaced_bin = self.root / "my project dir" / "bin"

        updated = ghark.cli.install_hooks(settings_path, bin_dir=spaced_bin)
        sig_cmd = updated["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        wake_cmd = updated["hooks"]["SessionStart"][0]["hooks"][0]["command"]

        self.assertEqual(
            shlex.split(sig_cmd), [str(spaced_bin / "ghark-hook-signature")]
        )
        self.assertEqual(
            shlex.split(wake_cmd),
            [str(spaced_bin / "ghark-hook-wake"), "86400"],
        )

    def test_install_hooks_dry_run_does_not_write(self) -> None:
        settings_path = self.root / "settings.json"
        result = self.runner.invoke(
            ghark.cli.app,
            ["setup", "--settings", str(settings_path), "--dry-run"],
        )
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("Dry run", result.output)
        self.assertIn("ghark-hook-signature", result.output)
        self.assertFalse(settings_path.exists())

    def test_setup_project_flag_targets_cwd_claude_settings(self) -> None:
        self.enterContext(contextlib.chdir(self.root))

        result = self.runner.invoke(ghark.cli.app, ["setup", "--project"])
        self.assertEqual(result.exit_code, 0, result.output)
        target = self.root / ".claude" / "settings.json"
        self.assertTrue(target.exists())
        data = json.loads(target.read_text(encoding="utf-8"))
        self.assertIn("PreToolUse", data["hooks"])

    def test_setup_rejects_corrupt_json_without_overwriting(self) -> None:
        settings_path = self.root / "settings.json"
        corrupt = "{not valid json"
        settings_path.write_text(corrupt, encoding="utf-8")

        result = self.runner.invoke(
            ghark.cli.app, ["setup", "--settings", str(settings_path)]
        )
        self.assertEqual(result.exit_code, 1)
        self.assertEqual(settings_path.read_text(encoding="utf-8"), corrupt)

    def test_setup_rejects_non_object_root_and_conflicting_flags(self) -> None:
        settings_path = self.root / "settings.json"
        settings_path.write_text("[]", encoding="utf-8")
        with self.assertRaises(ValueError):
            ghark.cli.install_hooks(settings_path)
        self.assertEqual(settings_path.read_text(encoding="utf-8"), "[]")

        conflict = self.runner.invoke(
            ghark.cli.app,
            ["setup", "--project", "--settings", str(settings_path)],
        )
        self.assertEqual(conflict.exit_code, 2)

    def test_setup_handles_empty_whitespace_settings_and_rejects_malformed_hooks(
        self,
    ) -> None:
        settings_path = self.root / "empty.json"
        settings_path.write_text("   \n\t ", encoding="utf-8")
        updated = ghark.cli.install_hooks(settings_path, bin_dir=self.root / "bin")
        self.assertIn("PreToolUse", updated["hooks"])

        for bad_payload in ({"hooks": []}, {"hooks": {"PreToolUse": "bad"}}):
            raw = json.dumps(bad_payload)
            bad_path = self.root / "bad.json"
            bad_path.write_text(raw, encoding="utf-8")
            with self.assertRaises(ValueError):
                ghark.cli.install_hooks(bad_path, bin_dir=self.root / "bin")
            self.assertEqual(bad_path.read_text(encoding="utf-8"), raw)

    def test_setup_rejects_invalid_timeout(self) -> None:
        settings_path = self.root / "settings.json"
        for bad in (0, -5, True):
            with self.assertRaises(ValueError):
                ghark.cli.install_hooks(settings_path, timeout=bad)  # type: ignore[arg-type]
        result = self.runner.invoke(
            ghark.cli.app,
            ["setup", "--settings", str(settings_path), "--timeout", "0"],
        )
        self.assertNotEqual(result.exit_code, 0)
        self.assertFalse(settings_path.exists())

    def test_hook_executable_prefers_executable_sibling_over_path(self) -> None:
        venv_bin = self.root / "venv" / "bin"
        venv_bin.mkdir(parents=True)
        fake_python = venv_bin / "python"
        fake_python.write_text("", encoding="utf-8")
        sibling = venv_bin / "ghark-hook-signature"
        sibling.write_text("#!/bin/sh\n", encoding="utf-8")
        sibling.chmod(0o755)

        with (
            mock.patch.object(sys, "executable", str(fake_python)),
            mock.patch(
                "shutil.which", return_value="/usr/local/bin/ghark-hook-signature"
            ),
        ):
            resolved = ghark.cli._hook_executable("ghark-hook-signature", None)
        self.assertEqual(resolved, str(sibling))

        # Non-executable sibling falls back to PATH.
        sibling.chmod(0o644)
        with (
            mock.patch.object(sys, "executable", str(fake_python)),
            mock.patch(
                "shutil.which", return_value="/usr/local/bin/ghark-hook-signature"
            ),
        ):
            fallback = ghark.cli._hook_executable("ghark-hook-signature", None)
        self.assertEqual(fallback, "/usr/local/bin/ghark-hook-signature")


class DoctorCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.settings_path = self.root / "settings.json"
        self.state_dir = self.root / "state"
        self.runner = CliRunner()

    def _make_hook_bin_dir(self, name: str = "bin") -> pathlib.Path:
        bin_dir = self.root / name
        bin_dir.mkdir(parents=True, exist_ok=True)
        for binary in (
            "ghark-hook-signature",
            "ghark-hook-subscribe",
            "ghark-hook-wake",
        ):
            script = bin_dir / binary
            script.write_text("#!/bin/sh\n", encoding="utf-8")
            script.chmod(0o755)
        return bin_dir

    def _run_offline_hooks_check(
        self,
        *,
        settings_path: pathlib.Path | None = None,
        project: bool = False,
        which: object = "/usr/bin/gh",
    ) -> ghark.cli.DoctorCheck:
        patch_which = (
            mock.patch("shutil.which", side_effect=which)
            if callable(which)
            else mock.patch("shutil.which", return_value=which)
        )
        with (
            mock.patch.dict(os.environ, {"GH_TOKEN": "tok"}, clear=True),
            patch_which,
        ):
            checks = ghark.cli.run_doctor(
                settings_path=settings_path,
                project=project,
                offline=True,
                state_dir=self.state_dir,
            )
        return next(c for c in checks if c.name == "hooks")

    def test_doctor_all_ok_with_live_probe_and_active_lease(self) -> None:
        ghark.cli.install_hooks(self.settings_path, bin_dir=self._make_hook_bin_dir())
        self.state_dir.mkdir()
        env = {"GH_TOKEN": "ghp_super_secret_value_123"}

        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch("shutil.which", return_value="/usr/local/bin/gh"),
            ghark.wake.server_lease(
                "s-active", (101,), pid=202, state_dir=self.state_dir
            ),
        ):
            checks = ghark.cli.run_doctor(
                settings_path=self.settings_path,
                state_dir=self.state_dir,
                api_probe=lambda token, host: "octocat",
            )

        by_name = {check.name: check for check in checks}
        self.assertEqual([c.status for c in checks], ["ok"] * 6)
        self.assertIn("GH_TOKEN", by_name["github_token"].detail)
        self.assertNotIn("ghp_super_secret_value_123", by_name["github_token"].detail)
        self.assertIn("@octocat", by_name["github_api"].detail)
        self.assertIn("1 active lease: s-active (pid 202)", by_name["state_dir"].detail)

    def test_doctor_cli_offline_exits_zero_and_never_leaks_token(self) -> None:
        ghark.cli.install_hooks(self.settings_path, bin_dir=self._make_hook_bin_dir())
        secret = "ghp_never_print_this_token"
        env = {
            "GH_TOKEN": secret,
            "XDG_STATE_HOME": str(self.root / "xdg"),
        }
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch("shutil.which", return_value="/usr/bin/gh"),
        ):
            result = self.runner.invoke(
                ghark.cli.app,
                ["doctor", "--settings", str(self.settings_path), "--offline"],
            )
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("[OK]", result.output)
        self.assertIn("Skipped (--offline)", result.output)
        self.assertNotIn(secret, result.output)

    def test_doctor_redacts_token_even_on_api_probe_exception(self) -> None:
        ghark.cli.install_hooks(self.settings_path, bin_dir=self._make_hook_bin_dir())
        secret = "ghp_secret_in_exc_999"

        def failing_probe(token: str, host: str) -> str:
            raise RuntimeError(f"Unauthorized with Bearer {token}")

        with (
            mock.patch.dict(os.environ, {"GH_TOKEN": secret}, clear=True),
            mock.patch("shutil.which", return_value="/usr/bin/gh"),
        ):
            checks = ghark.cli.run_doctor(
                settings_path=self.settings_path,
                state_dir=self.state_dir,
                api_probe=failing_probe,
            )

        api_check = next(c for c in checks if c.name == "github_api")
        self.assertEqual(api_check.status, "fail")
        self.assertNotIn(secret, api_check.detail)
        self.assertIn("<redacted>", api_check.detail)

    def test_doctor_reports_failures_for_missing_token_invalid_host_and_corrupt_hooks(
        self,
    ) -> None:
        self.settings_path.write_text("{corrupt", encoding="utf-8")
        with (
            mock.patch.dict(os.environ, {"GHARK_HOST": "127.0.0.1"}, clear=True),
            mock.patch("ghark.git.gh_auth_token", return_value=""),
            mock.patch("shutil.which", return_value=None),
        ):
            checks = ghark.cli.run_doctor(
                settings_path=self.settings_path,
                state_dir=self.state_dir,
            )
        by_name = {c.name: c for c in checks}
        self.assertEqual(by_name["github_host"].status, "fail")
        self.assertEqual(by_name["github_token"].status, "fail")
        self.assertEqual(by_name["github_api"].status, "warn")
        self.assertEqual(by_name["gh_cli"].status, "warn")
        self.assertEqual(by_name["hooks"].status, "fail")

    def test_doctor_warns_on_missing_and_legacy_uv_hooks_and_exits_one_on_fail(
        self,
    ) -> None:
        legacy = {
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "Bash",
                        "hooks": [
                            {
                                "type": "command",
                                "command": (
                                    "uv run --directory /repo ghark-hook-signature"
                                ),
                            }
                        ],
                    }
                ],
                "SessionStart": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": (
                                    "uv run --directory /repo ghark-hook-wake 86400"
                                ),
                                "asyncRewake": True,
                            }
                        ]
                    }
                ],
                "PostToolUse": [
                    {
                        "matcher": "mcp__ghark__pending_events",
                        "hooks": [
                            {
                                "type": "command",
                                "command": (
                                    "uv run --directory /repo ghark-hook-wake 86400"
                                ),
                                "asyncRewake": True,
                            }
                        ],
                    },
                    {
                        "matcher": "Bash",
                        "hooks": [
                            {
                                "type": "command",
                                "command": (
                                    "uv run --directory /repo ghark-hook-subscribe"
                                ),
                            }
                        ],
                    },
                ],
            }
        }
        self.settings_path.write_text(json.dumps(legacy), encoding="utf-8")
        with (
            mock.patch.dict(os.environ, {"GH_TOKEN": "tok"}, clear=True),
            mock.patch("shutil.which", return_value="/usr/bin/gh"),
        ):
            checks = ghark.cli.run_doctor(
                settings_path=self.settings_path,
                offline=True,
                state_dir=self.state_dir,
            )
        hooks_check = next(c for c in checks if c.name == "hooks")
        self.assertEqual(hooks_check.status, "warn")
        self.assertIn("uv run", hooks_check.detail)

        # Missing settings file produces warn (not fail), while missing token exits 1.
        missing_settings = self.root / "missing.json"
        with (
            mock.patch.dict(
                os.environ,
                {"XDG_STATE_HOME": str(self.root / "xdg")},
                clear=True,
            ),
            mock.patch("ghark.git.gh_auth_token", return_value=""),
            mock.patch("shutil.which", return_value=None),
        ):
            result = self.runner.invoke(
                ghark.cli.app,
                ["doctor", "--settings", str(missing_settings), "--offline"],
            )
        self.assertEqual(result.exit_code, 1)
        self.assertIn("[FAIL] github_token:", result.output)
        self.assertIn("[WARN] hooks:", result.output)

    def test_doctor_fails_when_state_dir_is_a_regular_file(self) -> None:
        ghark.cli.install_hooks(self.settings_path, bin_dir=self._make_hook_bin_dir())
        file_as_dir = self.root / "not-a-dir"
        file_as_dir.write_text("oops", encoding="utf-8")

        with (
            mock.patch.dict(os.environ, {"GH_TOKEN": "tok"}, clear=True),
            mock.patch("shutil.which", return_value="/usr/bin/gh"),
        ):
            checks = ghark.cli.run_doctor(
                settings_path=self.settings_path,
                offline=True,
                state_dir=file_as_dir,
            )
        state_check = next(c for c in checks if c.name == "state_dir")
        self.assertEqual(state_check.status, "fail")
        self.assertIn("not a directory", state_check.detail)

    def test_doctor_empty_settings_warns_and_malformed_hooks_fail_consistently(
        self,
    ) -> None:
        empty_path = self.root / "empty.json"
        empty_path.write_text("  \n", encoding="utf-8")
        with (
            mock.patch.dict(
                os.environ,
                {"GH_TOKEN": "tok", "XDG_STATE_HOME": str(self.root / "xdg")},
                clear=True,
            ),
            mock.patch("shutil.which", return_value=None),
        ):
            checks = ghark.cli.run_doctor(
                settings_path=empty_path, offline=True, state_dir=self.state_dir
            )
            cli_result = self.runner.invoke(
                ghark.cli.app,
                ["doctor", "--settings", str(empty_path), "--offline"],
            )
        by_name = {c.name: c for c in checks}
        self.assertEqual(by_name["hooks"].status, "warn")
        self.assertEqual(by_name["gh_cli"].status, "warn")
        # Warnings without failures must exit 0.
        self.assertEqual(cli_result.exit_code, 0, cli_result.output)

        for bad_payload in ({"hooks": []}, {"hooks": {"PreToolUse": "bad"}}):
            bad_path = self.root / "bad_hooks.json"
            bad_path.write_text(json.dumps(bad_payload), encoding="utf-8")
            with (
                mock.patch.dict(os.environ, {"GH_TOKEN": "tok"}, clear=True),
                mock.patch("shutil.which", return_value="/usr/bin/gh"),
            ):
                checks = ghark.cli.run_doctor(
                    settings_path=bad_path, offline=True, state_dir=self.state_dir
                )
            hooks_check = next(c for c in checks if c.name == "hooks")
            self.assertEqual(hooks_check.status, "fail")

    def test_doctor_whitespace_token_enterprise_host_and_project_flag(self) -> None:
        # Whitespace-only GH_TOKEN falls back to failure when gh has no token.
        with (
            mock.patch.dict(os.environ, {"GH_TOKEN": "   \t  "}, clear=True),
            mock.patch("ghark.git.gh_auth_token", return_value=""),
            mock.patch("shutil.which", return_value="/usr/bin/gh"),
        ):
            checks = ghark.cli.run_doctor(
                settings_path=self.settings_path, offline=True, state_dir=self.state_dir
            )
        token_check = next(c for c in checks if c.name == "github_token")
        self.assertEqual(token_check.status, "fail")

        # Enterprise host resolves GH_ENTERPRISE_TOKEN and --project inspects cwd.
        self.enterContext(contextlib.chdir(self.root))
        project_settings = self.root / ".claude" / "settings.json"
        ghark.cli.install_hooks(project_settings, bin_dir=self._make_hook_bin_dir())
        env = {
            "GHARK_HOST": "git.corp.example",
            "GH_ENTERPRISE_TOKEN": "ghe_secret_token_xyz",
            "XDG_STATE_HOME": str(self.root / "xdg"),
        }
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch("shutil.which", return_value="/usr/bin/gh"),
        ):
            result = self.runner.invoke(
                ghark.cli.app, ["doctor", "--project", "--offline"]
            )
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("git.corp.example", result.output)
        self.assertIn("GH_ENTERPRISE_TOKEN", result.output)
        self.assertIn("[OK]   hooks:", result.output)
        self.assertNotIn("ghe_secret_token_xyz", result.output)

    def test_doctor_probe_viewer_login_redacts_token_on_client_error(self) -> None:
        ghark.cli.install_hooks(self.settings_path, bin_dir=self._make_hook_bin_dir())
        secret = "ghp_live_probe_secret_456"

        async def boom(self_client: object) -> str:
            raise RuntimeError(f"401 for token {secret}")

        with (
            mock.patch.dict(os.environ, {"GH_TOKEN": secret}, clear=True),
            mock.patch("shutil.which", return_value="/usr/bin/gh"),
            mock.patch("ghark.gh.GitHubClient.viewer_login", new=boom),
        ):
            checks = ghark.cli.run_doctor(
                settings_path=self.settings_path, state_dir=self.state_dir
            )
        api_check = next(c for c in checks if c.name == "github_api")
        self.assertEqual(api_check.status, "fail")
        self.assertNotIn(secret, api_check.detail)
        self.assertIn("<redacted>", api_check.detail)

    def test_doctor_handles_dangling_symlink_and_unwritable_state_dirs(self) -> None:
        ghark.cli.install_hooks(self.settings_path, bin_dir=self._make_hook_bin_dir())
        dangling = self.root / "dangling-state"
        dangling.symlink_to(self.root / "does-not-exist")

        with (
            mock.patch.dict(os.environ, {"GH_TOKEN": "tok"}, clear=True),
            mock.patch("shutil.which", return_value="/usr/bin/gh"),
        ):
            checks = ghark.cli.run_doctor(
                settings_path=self.settings_path, offline=True, state_dir=dangling
            )
        state_check = next(c for c in checks if c.name == "state_dir")
        self.assertEqual(state_check.status, "fail")
        self.assertIn("dangling symlink", state_check.detail)

        if os.geteuid() == 0:
            return

        readonly_dir = self.root / "readonly-state"
        readonly_dir.mkdir()
        readonly_dir.chmod(0o555)
        self.addCleanup(readonly_dir.chmod, 0o755)
        with (
            mock.patch.dict(os.environ, {"GH_TOKEN": "tok"}, clear=True),
            mock.patch("shutil.which", return_value="/usr/bin/gh"),
        ):
            ro_checks = ghark.cli.run_doctor(
                settings_path=self.settings_path, offline=True, state_dir=readonly_dir
            )
        ro_state = next(c for c in ro_checks if c.name == "state_dir")
        self.assertEqual(ro_state.status, "fail")
        self.assertIn("not writable", ro_state.detail)

        locked_parent = self.root / "locked-parent"
        locked_parent.mkdir()
        nested_state = locked_parent / "ghark"
        locked_settings = locked_parent / "settings.json"
        locked_parent.chmod(0o000)
        self.addCleanup(locked_parent.chmod, 0o755)
        with (
            mock.patch.dict(os.environ, {"GH_TOKEN": "tok"}, clear=True),
            mock.patch("shutil.which", return_value="/usr/bin/gh"),
        ):
            locked_checks = ghark.cli.run_doctor(
                settings_path=locked_settings, offline=True, state_dir=nested_state
            )
        by_name = {c.name: c for c in locked_checks}
        self.assertEqual(by_name["state_dir"].status, "fail")
        self.assertEqual(by_name["hooks"].status, "fail")

    def test_doctor_detects_missing_and_non_executable_hook_binaries(self) -> None:
        # Direct console-script paths that do not exist fail.
        ghark.cli.install_hooks(self.settings_path, bin_dir=self.root / "missing-bin")
        missing_check = self._run_offline_hooks_check(settings_path=self.settings_path)
        self.assertEqual(missing_check.status, "fail")
        self.assertIn("PreToolUse:ghark-hook-signature", missing_check.detail)
        self.assertIn("missing or not executable", missing_check.detail)

        # Existing file without execute permission fails (non-root).
        bin_dir = self._make_hook_bin_dir("chmod-bin")
        ghark.cli.install_hooks(self.settings_path, bin_dir=bin_dir)
        sig_bin = bin_dir / "ghark-hook-signature"
        if os.geteuid() != 0:
            sig_bin.chmod(0o644)
            non_exec = self._run_offline_hooks_check(settings_path=self.settings_path)
            self.assertEqual(non_exec.status, "fail")
            self.assertIn("PreToolUse:ghark-hook-signature", non_exec.detail)
            self.assertIn("missing or not executable", non_exec.detail)
            sig_bin.chmod(0o755)

        # Bare binary names are resolved via PATH.
        bare = {
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "Bash",
                        "hooks": [
                            {"type": "command", "command": "ghark-hook-signature"}
                        ],
                    }
                ],
                "SessionStart": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": "ghark-hook-wake 86400",
                                "asyncRewake": True,
                            }
                        ]
                    }
                ],
                "PostToolUse": [
                    {
                        "matcher": "mcp__ghark__pending_events",
                        "hooks": [
                            {
                                "type": "command",
                                "command": "ghark-hook-wake 86400",
                                "asyncRewake": True,
                            }
                        ],
                    },
                    {
                        "matcher": "Bash",
                        "hooks": [
                            {"type": "command", "command": "ghark-hook-subscribe"}
                        ],
                    },
                ],
            }
        }
        self.settings_path.write_text(json.dumps(bare), encoding="utf-8")
        not_on_path = self._run_offline_hooks_check(
            settings_path=self.settings_path,
            which=lambda name: "/usr/bin/gh" if name == "gh" else None,
        )
        self.assertEqual(not_on_path.status, "fail")
        self.assertIn("ghark-hook-signature", not_on_path.detail)

        on_path = self._run_offline_hooks_check(
            settings_path=self.settings_path,
            which=lambda name: f"/usr/local/bin/{name}",
        )
        self.assertEqual(on_path.status, "ok")

    def test_doctor_detects_missing_or_false_async_rewake(self) -> None:
        bin_dir = self._make_hook_bin_dir()
        data = ghark.cli.install_hooks(self.settings_path, bin_dir=bin_dir)

        del data["hooks"]["SessionStart"][0]["hooks"][0]["asyncRewake"]
        self.settings_path.write_text(json.dumps(data), encoding="utf-8")
        missing_flag = self._run_offline_hooks_check(settings_path=self.settings_path)
        self.assertEqual(missing_flag.status, "fail")
        self.assertIn("SessionStart:ghark-hook-wake", missing_flag.detail)
        self.assertIn("asyncRewake", missing_flag.detail)

        data = ghark.cli.install_hooks(self.settings_path, bin_dir=bin_dir)
        data["hooks"]["PostToolUse"][0]["hooks"][0]["asyncRewake"] = False
        self.settings_path.write_text(json.dumps(data), encoding="utf-8")
        false_flag = self._run_offline_hooks_check(settings_path=self.settings_path)
        self.assertEqual(false_flag.status, "fail")
        self.assertIn("PostToolUse:ghark-hook-wake", false_flag.detail)
        self.assertIn("asyncRewake", false_flag.detail)

    def test_doctor_detects_wrong_matcher_and_accepts_session_start_wildcards(
        self,
    ) -> None:
        bin_dir = self._make_hook_bin_dir()

        # Wrong PreToolUse matcher.
        data = ghark.cli.install_hooks(self.settings_path, bin_dir=bin_dir)
        data["hooks"]["PreToolUse"][0]["matcher"] = "Write"
        self.settings_path.write_text(json.dumps(data), encoding="utf-8")
        bad_pre = self._run_offline_hooks_check(settings_path=self.settings_path)
        self.assertEqual(bad_pre.status, "fail")
        self.assertIn("PreToolUse:ghark-hook-signature", bad_pre.detail)
        self.assertIn("'Write'", bad_pre.detail)
        self.assertIn("'Bash'", bad_pre.detail)

        # Wrong PostToolUse wake matcher.
        data = ghark.cli.install_hooks(self.settings_path, bin_dir=bin_dir)
        data["hooks"]["PostToolUse"][0]["matcher"] = "Bash"
        self.settings_path.write_text(json.dumps(data), encoding="utf-8")
        bad_post = self._run_offline_hooks_check(settings_path=self.settings_path)
        self.assertEqual(bad_post.status, "fail")
        self.assertIn("PostToolUse:ghark-hook-wake", bad_post.detail)
        self.assertIn("'mcp__ghark__pending_events'", bad_post.detail)

        # Unexpected matcher on SessionStart fails, while "" and "*" pass.
        data = ghark.cli.install_hooks(self.settings_path, bin_dir=bin_dir)
        data["hooks"]["SessionStart"][0]["matcher"] = "Bash"
        self.settings_path.write_text(json.dumps(data), encoding="utf-8")
        bad_start = self._run_offline_hooks_check(settings_path=self.settings_path)
        self.assertEqual(bad_start.status, "fail")
        self.assertIn("SessionStart:ghark-hook-wake", bad_start.detail)

        for allowed_matcher in ("", "*"):
            data["hooks"]["SessionStart"][0]["matcher"] = allowed_matcher
            self.settings_path.write_text(json.dumps(data), encoding="utf-8")
            ok_check = self._run_offline_hooks_check(settings_path=self.settings_path)
            self.assertEqual(ok_check.status, "ok", ok_check.detail)

        # Missing required matcher fails.
        data = ghark.cli.install_hooks(self.settings_path, bin_dir=bin_dir)
        del data["hooks"]["PreToolUse"][0]["matcher"]
        self.settings_path.write_text(json.dumps(data), encoding="utf-8")
        missing_matcher = self._run_offline_hooks_check(
            settings_path=self.settings_path
        )
        self.assertEqual(missing_matcher.status, "fail")
        self.assertIn("missing matcher", missing_matcher.detail)

        # Ghark hook placed under an unexpected event fails.
        data = ghark.cli.install_hooks(self.settings_path, bin_dir=bin_dir)
        data["hooks"]["Stop"] = [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": str(bin_dir / "ghark-hook-signature"),
                    }
                ]
            }
        ]
        self.settings_path.write_text(json.dumps(data), encoding="utf-8")
        unexpected = self._run_offline_hooks_check(settings_path=self.settings_path)
        self.assertEqual(unexpected.status, "fail")
        self.assertIn(
            "unexpected hook slot Stop:ghark-hook-signature", unexpected.detail
        )

    def test_doctor_evaluates_per_file_completeness_without_cross_file_union(
        self,
    ) -> None:
        bin_dir = self._make_hook_bin_dir()
        fake_home = self.root / "home"
        fake_project = self.root / "project"
        fake_home.mkdir()
        fake_project.mkdir()
        user_settings = fake_home / ".claude" / "settings.json"
        project_settings = fake_project / ".claude" / "settings.json"

        self.enterContext(contextlib.chdir(fake_project))

        # Split the 4 valid hooks across user (2) and project (2): must NOT pass OK.
        full = ghark.cli.install_hooks(self.root / "template.json", bin_dir=bin_dir)
        user_settings.parent.mkdir(parents=True)
        project_settings.parent.mkdir(parents=True)
        user_settings.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": full["hooks"]["PreToolUse"],
                        "SessionStart": full["hooks"]["SessionStart"],
                    }
                }
            ),
            encoding="utf-8",
        )
        project_settings.write_text(
            json.dumps({"hooks": {"PostToolUse": full["hooks"]["PostToolUse"]}}),
            encoding="utf-8",
        )
        with mock.patch.object(pathlib.Path, "home", return_value=fake_home):
            split_check = self._run_offline_hooks_check()
        self.assertEqual(split_check.status, "warn")
        self.assertIn("no single settings file has all 4 hooks", split_check.detail)

        # Complete in user settings alone (project has only unrelated hooks) -> OK.
        ghark.cli.install_hooks(user_settings, bin_dir=bin_dir)
        project_settings.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PostToolUse": [
                            {
                                "matcher": "Edit",
                                "hooks": [{"type": "command", "command": "ruff check"}],
                            }
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        with mock.patch.object(pathlib.Path, "home", return_value=fake_home):
            user_only_ok = self._run_offline_hooks_check()
        self.assertEqual(user_only_ok.status, "ok", user_only_ok.detail)
        self.assertIn(str(user_settings), user_only_ok.detail)

        # Complete in project settings alone (user has no ghark hooks) -> OK.
        user_settings.write_text("{}", encoding="utf-8")
        ghark.cli.install_hooks(project_settings, bin_dir=bin_dir)
        with mock.patch.object(pathlib.Path, "home", return_value=fake_home):
            project_only_ok = self._run_offline_hooks_check()
        self.assertEqual(project_only_ok.status, "ok", project_only_ok.detail)
        self.assertIn(str(project_settings), project_only_ok.detail)

        # Complete in user settings + legacy uv in project -> WARN naming project.
        ghark.cli.install_hooks(user_settings, bin_dir=bin_dir)
        legacy_project = {
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "Bash",
                        "hooks": [
                            {
                                "type": "command",
                                "command": (
                                    "uv run --directory /repo ghark-hook-signature"
                                ),
                            }
                        ],
                    }
                ]
            }
        }
        project_settings.write_text(json.dumps(legacy_project), encoding="utf-8")
        with mock.patch.object(pathlib.Path, "home", return_value=fake_home):
            legacy_other = self._run_offline_hooks_check()
        self.assertEqual(legacy_other.status, "warn")
        self.assertIn("legacy 'uv run' hooks found in", legacy_other.detail)
        self.assertIn(str(project_settings), legacy_other.detail)

        # Complete in user settings + broken ghark hook in project settings -> FAIL.
        ghark.cli.install_hooks(user_settings, bin_dir=bin_dir)
        broken_project = {
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "Write",
                        "hooks": [
                            {
                                "type": "command",
                                "command": str(bin_dir / "ghark-hook-signature"),
                            }
                        ],
                    }
                ]
            }
        }
        project_settings.write_text(json.dumps(broken_project), encoding="utf-8")
        with mock.patch.object(pathlib.Path, "home", return_value=fake_home):
            broken_other = self._run_offline_hooks_check()
        self.assertEqual(broken_other.status, "fail")
        self.assertIn(str(project_settings), broken_other.detail)

    def test_doctor_flags_malformed_shell_quoting_bad_type_and_bad_tilde_user(
        self,
    ) -> None:
        bin_dir = self._make_hook_bin_dir()

        # Unbalanced quote on a valid binary fails doctor, and setup repairs it.
        data = ghark.cli.install_hooks(self.settings_path, bin_dir=bin_dir)
        data["hooks"]["SessionStart"][0]["hooks"][0]["command"] = (
            f"{bin_dir / 'ghark-hook-wake'} '86400"
        )
        self.settings_path.write_text(json.dumps(data), encoding="utf-8")
        bad_quote = self._run_offline_hooks_check(settings_path=self.settings_path)
        self.assertEqual(bad_quote.status, "fail")
        self.assertIn("invalid shell quoting", bad_quote.detail)

        ghark.cli.install_hooks(self.settings_path, bin_dir=bin_dir)
        repaired = self._run_offline_hooks_check(settings_path=self.settings_path)
        self.assertEqual(repaired.status, "ok", repaired.detail)

        # Hook with non-'command' or missing 'type' fails doctor.
        for bad_type in ("prompt", None):
            data = ghark.cli.install_hooks(self.settings_path, bin_dir=bin_dir)
            hook = data["hooks"]["PreToolUse"][0]["hooks"][0]
            if bad_type is None:
                del hook["type"]
            else:
                hook["type"] = bad_type
            self.settings_path.write_text(json.dumps(data), encoding="utf-8")
            bad_type_check = self._run_offline_hooks_check(
                settings_path=self.settings_path
            )
            self.assertEqual(bad_type_check.status, "fail")
            self.assertIn("expected 'command'", bad_type_check.detail)

        # Unresolvable ~unknownuser path fails cleanly instead of raising RuntimeError.
        data = ghark.cli.install_hooks(self.settings_path, bin_dir=bin_dir)
        data["hooks"]["PreToolUse"][0]["hooks"][0]["command"] = (
            "~ghark_no_such_user_xyz/bin/ghark-hook-signature"
        )
        self.settings_path.write_text(json.dumps(data), encoding="utf-8")
        bad_tilde = self._run_offline_hooks_check(settings_path=self.settings_path)
        self.assertEqual(bad_tilde.status, "fail")
        self.assertIn("missing or not executable", bad_tilde.detail)

    def test_doctor_and_setup_handle_env_wrappers_and_ignore_env_var_values(
        self,
    ) -> None:
        bin_dir = self._make_hook_bin_dir()

        # Bare `env` wrapper with options + assignments resolves inner executable.
        data = ghark.cli.install_hooks(self.settings_path, bin_dir=bin_dir)
        sig_path = bin_dir / "ghark-hook-signature"
        data["hooks"]["PreToolUse"][0]["hooks"][0]["command"] = (
            f"env -i -u FOO GHARK_HOST=ghe.example {sig_path}"
        )
        self.settings_path.write_text(json.dumps(data), encoding="utf-8")
        ok_env = self._run_offline_hooks_check(settings_path=self.settings_path)
        self.assertEqual(ok_env.status, "ok", ok_env.detail)

        # Bare `env` wrapping a missing ghark binary fails.
        data["hooks"]["PreToolUse"][0]["hooks"][0]["command"] = (
            "env FOO=1 /nonexistent/ghark-hook-signature"
        )
        self.settings_path.write_text(json.dumps(data), encoding="utf-8")
        missing_inner = self._run_offline_hooks_check(settings_path=self.settings_path)
        self.assertEqual(missing_inner.status, "fail")
        self.assertIn("/nonexistent/ghark-hook-signature", missing_inner.detail)

        # Broken explicit /bad/env fails even if inner ghark binary exists.
        data["hooks"]["PreToolUse"][0]["hooks"][0]["command"] = (
            f"/bad/env FOO=1 {sig_path}"
        )
        self.settings_path.write_text(json.dumps(data), encoding="utf-8")
        bad_env = self._run_offline_hooks_check(settings_path=self.settings_path)
        self.assertEqual(bad_env.status, "fail")
        self.assertIn("/bad/env", bad_env.detail)

        # Unrelated hooks with ghark names in VAR=val prefixes are not ghark hooks.
        data = ghark.cli.install_hooks(self.settings_path, bin_dir=bin_dir)
        unrelated_direct = {
            "type": "command",
            "command": "LOG=/tmp/ghark-hook-wake /usr/local/bin/custom-hook",
        }
        unrelated_env = {
            "type": "command",
            "command": "env LOG=/tmp/ghark-hook-wake /usr/local/bin/custom-hook",
        }
        data["hooks"]["Stop"] = [{"hooks": [unrelated_direct, unrelated_env]}]
        self.settings_path.write_text(json.dumps(data), encoding="utf-8")

        ok_unrelated = self._run_offline_hooks_check(settings_path=self.settings_path)
        self.assertEqual(ok_unrelated.status, "ok", ok_unrelated.detail)

        updated = ghark.cli.install_hooks(self.settings_path, bin_dir=bin_dir)
        self.assertEqual(
            updated["hooks"]["Stop"], [{"hooks": [unrelated_direct, unrelated_env]}]
        )

    def test_install_hooks_cleans_stray_ghark_hooks_in_unmanaged_events(self) -> None:
        bin_dir = self._make_hook_bin_dir()
        data = ghark.cli.install_hooks(self.settings_path, bin_dir=bin_dir)
        data["hooks"]["Stop"] = [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": str(bin_dir / "ghark-hook-signature"),
                    }
                ]
            }
        ]
        data["hooks"]["Notification"] = [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": str(bin_dir / "ghark-hook-wake"),
                    },
                    {"type": "command", "command": "notify-user"},
                ]
            }
        ]
        data["hooks"]["UserPromptSubmit"] = []
        self.settings_path.write_text(json.dumps(data), encoding="utf-8")

        before = self._run_offline_hooks_check(settings_path=self.settings_path)
        self.assertEqual(before.status, "fail")

        updated = ghark.cli.install_hooks(self.settings_path, bin_dir=bin_dir)
        self.assertNotIn("Stop", updated["hooks"])
        self.assertEqual(
            updated["hooks"]["Notification"],
            [{"hooks": [{"type": "command", "command": "notify-user"}]}],
        )
        self.assertEqual(updated["hooks"]["UserPromptSubmit"], [])

        after = self._run_offline_hooks_check(settings_path=self.settings_path)
        self.assertEqual(after.status, "ok", after.detail)

    def test_install_hooks_preserves_unrelated_empty_hook_groups(self) -> None:
        bin_dir = self._make_hook_bin_dir()
        existing = {
            "hooks": {
                "PreToolUse": [{"matcher": "Write", "hooks": []}],
                "Stop": [{"matcher": "Custom", "hooks": []}],
            }
        }
        self.settings_path.write_text(json.dumps(existing), encoding="utf-8")

        updated = ghark.cli.install_hooks(self.settings_path, bin_dir=bin_dir)

        self.assertEqual(
            updated["hooks"]["PreToolUse"][0], {"matcher": "Write", "hooks": []}
        )
        self.assertEqual(updated["hooks"]["Stop"], [{"matcher": "Custom", "hooks": []}])

    def test_doctor_detects_wake_hook_timeout_mismatches_and_invalid_values(
        self,
    ) -> None:
        bin_dir = self._make_hook_bin_dir()

        # CLI timeout disagrees with JSON timeout.
        data = ghark.cli.install_hooks(
            self.settings_path, bin_dir=bin_dir, timeout=3600
        )
        data["hooks"]["SessionStart"][0]["hooks"][0]["timeout"] = 86400
        self.settings_path.write_text(json.dumps(data), encoding="utf-8")
        mismatch = self._run_offline_hooks_check(settings_path=self.settings_path)
        self.assertEqual(mismatch.status, "fail")
        self.assertIn("does not match hook timeout", mismatch.detail)

        # Missing CLI timeout defaults to 86400, which mismatches JSON timeout 3600.
        data = ghark.cli.install_hooks(
            self.settings_path, bin_dir=bin_dir, timeout=3600
        )
        data["hooks"]["SessionStart"][0]["hooks"][0]["command"] = str(
            bin_dir / "ghark-hook-wake"
        )
        self.settings_path.write_text(json.dumps(data), encoding="utf-8")
        default_mismatch = self._run_offline_hooks_check(
            settings_path=self.settings_path
        )
        self.assertEqual(default_mismatch.status, "fail")
        self.assertIn("does not match hook timeout", default_mismatch.detail)

        # Invalid CLI timeout argument fails.
        data = ghark.cli.install_hooks(self.settings_path, bin_dir=bin_dir)
        data["hooks"]["PostToolUse"][0]["hooks"][0]["command"] = (
            f"{bin_dir / 'ghark-hook-wake'} not-a-number"
        )
        self.settings_path.write_text(json.dumps(data), encoding="utf-8")
        bad_cli = self._run_offline_hooks_check(settings_path=self.settings_path)
        self.assertEqual(bad_cli.status, "fail")
        self.assertIn("invalid CLI timeout", bad_cli.detail)

        # Invalid JSON timeout value fails.
        data = ghark.cli.install_hooks(self.settings_path, bin_dir=bin_dir)
        data["hooks"]["PostToolUse"][0]["hooks"][0]["timeout"] = True
        self.settings_path.write_text(json.dumps(data), encoding="utf-8")
        bad_json = self._run_offline_hooks_check(settings_path=self.settings_path)
        self.assertEqual(bad_json.status, "fail")
        self.assertIn("invalid timeout", bad_json.detail)

    def test_setup_output_passes_doctor_hook_checks_cleanly(self) -> None:
        # Setup with spaced executable path passes doctor cleanly.
        spaced_bin = self._make_hook_bin_dir("my project dir/bin")
        ghark.cli.install_hooks(self.settings_path, bin_dir=spaced_bin)
        spaced_check = self._run_offline_hooks_check(settings_path=self.settings_path)
        self.assertEqual(spaced_check.status, "ok", spaced_check.detail)

        # End-to-end CLI: `ghark setup --settings` followed by `ghark doctor --offline`.
        cli_settings = self.root / "cli-settings.json"
        setup_result = self.runner.invoke(
            ghark.cli.app, ["setup", "--settings", str(cli_settings)]
        )
        self.assertEqual(setup_result.exit_code, 0, setup_result.output)

        env = {"GH_TOKEN": "tok", "XDG_STATE_HOME": str(self.root / "xdg")}
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch("shutil.which", return_value="/usr/bin/gh"),
        ):
            doctor_result = self.runner.invoke(
                ghark.cli.app,
                ["doctor", "--settings", str(cli_settings), "--offline"],
            )
        self.assertEqual(doctor_result.exit_code, 0, doctor_result.output)
        self.assertIn("[OK]   hooks:", doctor_result.output)

    def test_doctor_rejects_conflicting_project_and_settings_flags(self) -> None:
        conflict = self.runner.invoke(
            ghark.cli.app,
            ["doctor", "--project", "--settings", str(self.settings_path)],
        )
        self.assertEqual(conflict.exit_code, 2)
        with self.assertRaises(ValueError):
            ghark.cli.run_doctor(
                project=True, settings_path=self.settings_path, offline=True
            )


class ActiveLeasesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state_dir = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_active_leases_filters_invalid_and_unlocked_and_handles_missing_dir(
        self,
    ) -> None:
        missing = self.state_dir / "missing"
        self.assertEqual(ghark.wake.active_leases(state_dir=missing), ())

        # Invalid session filename and stale unlocked lease are ignored.
        (self.state_dir / "bad name.alive").write_text("{}", encoding="utf-8")
        (self.state_dir / "stale-session.alive").write_text(
            '{"version": 1, "pid": 999, "ancestors": []}\n', encoding="utf-8"
        )
        self.assertEqual(ghark.wake.active_leases(state_dir=self.state_dir), ())

        with ghark.wake.server_lease(
            "live-session", (10,), pid=20, state_dir=self.state_dir
        ):
            leases = ghark.wake.active_leases(state_dir=self.state_dir)
        self.assertEqual(len(leases), 1)
        self.assertEqual(leases[0].session, "live-session")
        self.assertEqual(leases[0].pid, 20)
        self.assertEqual(leases[0].ancestors, (10,))

        # OSError during directory scan degrades cleanly to empty tuple.
        with mock.patch.object(pathlib.Path, "glob", side_effect=OSError("denied")):
            self.assertEqual(ghark.wake.active_leases(state_dir=self.state_dir), ())


if __name__ == "__main__":
    unittest.main()
