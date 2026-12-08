"""Offline tests for the Textual frontend and its safe execution boundary."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import call, patch

from tui_core import (
    Outcome, cli_issue_outcome, command_for_step, mask_email, needs_setup, outcome_for_stage,
    readable_issue_line, read_fresh_report, report_summary, runtime_error_outcome,
    safe_launch_diagnostic, validate_step,
)


class CoreTests(unittest.TestCase):
    def test_run_child_reports_process_and_returns_output(self):
        import sys
        from tui import run_child

        seen = []
        result = run_child([sys.executable, "-c", "print('scan-ok')"], timeout=60,
                           cancellable=True, on_start=seen.append)
        self.assertEqual(0, result.returncode)
        self.assertEqual("scan-ok", result.stdout.strip())
        self.assertEqual(2, len(seen))
        self.assertIsNotNone(seen[0])
        self.assertIsNone(seen[1])

    def test_run_child_timeout_ends_the_child(self):
        import sys
        from tui import run_child

        seen = []
        with self.assertRaises(subprocess.TimeoutExpired):
            run_child([sys.executable, "-c", "import time; time.sleep(30)"], timeout=1,
                      cancellable=True, on_start=seen.append)
        self.assertIsNotNone(seen[0].poll())
        self.assertIsNone(seen[-1])

    def test_non_cancellable_child_has_no_killing_deadline(self):
        from tui import run_child
        with patch("tui.subprocess.Popen") as popen:
            child = popen.return_value
            child.communicate.return_value = ("ok", "")
            child.returncode = 0
            result = run_child(["mock"], timeout=240, cancellable=False)
            child.communicate.assert_called_once_with(timeout=None)
            child.kill.assert_not_called()
            self.assertEqual(result.stdout, "ok")

    def test_ultra_failure_maps_issues_safe_details_and_timeouts(self):
        from tui import GoogleAITUI

        status, message, notice = GoogleAITUI._ultra_failure("TIMEOUT", launching=False)
        self.assertIn("timed out", status)
        self.assertIn("No checkout opened", message)
        self.assertIsNone(notice)

        status, message, notice = GoogleAITUI._ultra_failure("START_FAILED", launching=True)
        self.assertIn("Could not start", status)
        self.assertIn("Google Play", message)
        self.assertIsNone(notice)

        status, message, notice = GoogleAITUI._ultra_failure(
            "EPLUS_ISSUE:app_not_started\n[X] Google One did not start.", launching=False)
        self.assertIn("Google One could not be opened", status)
        self.assertIn("No checkout opened", message)
        self.assertIsNotNone(notice)

        status, message, notice = GoogleAITUI._ultra_failure(
            "[X] Account private@example.com has no offer.", launching=False)
        self.assertIn("Could not verify offers", status)
        self.assertNotIn("private@example.com", message)
        self.assertIn("[account hidden]", message)
        self.assertIsNone(notice)

    def test_record_ultra_output_redacts_identifiers_and_scan_json(self):
        from tui import GoogleAITUI

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            app._record_ultra_output(
                "EPLUS_ULTRA_SCAN:[{\"product\":\"g1.ai.pro\"}]\n"
                "EPLUS_ISSUE:app_not_started\n"
                "Checking tester@example.com on emulator-5554\n"
                "EPLUS_ULTRA_LAUNCHED\n",
                "stderr line for tester@example.com on emulator-5554\n",
                "emulator-5554",
            )
            logged = "\n".join(app._last_output)
            self.assertIn("Ultra bundle scan completed.", logged)
            self.assertIn("Google One could not be opened", logged)
            self.assertIn("Ultra checkout launch requested on Android.", logged)
            self.assertNotIn("EPLUS_ULTRA_SCAN:", logged)
            self.assertNotIn("EPLUS_ISSUE:", logged)
            self.assertNotIn("tester@example.com", logged)
            self.assertNotIn("emulator-5554", logged)
            self.assertIn("[account hidden]", logged)
            self.assertIn("[device hidden]", logged)
    def test_toolkit_version_identifies_exact_tags_and_untagged_builds(self):
        from tui_core import ToolkitBuild, toolkit_build

        commit = "abc1234" + "0" * 33
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            with patch("tui_core.subprocess.run") as run:
                self.assertEqual(toolkit_build(repo), ToolkitBuild("unknown"))
                run.assert_not_called()
                (repo / ".git").touch()
                run.return_value.stdout = f"{commit}\nHEAD -> refs/heads/dev, tag: refs/tags/2.0.0-rc.1"
                self.assertEqual(toolkit_build(repo), ToolkitBuild("v2.0.0-rc.1", commit, True, "dev"))
                run.return_value.stdout = f"{commit}\nHEAD -> refs/heads/main, tag: refs/tags/2.0.0-rc.1, tag: refs/tags/2.0.0"
                self.assertEqual(toolkit_build(repo), ToolkitBuild("v2.0.0", commit, True))
                run.return_value.stdout = f"{commit}\nHEAD -> refs/heads/2.0.0, tag: refs/tags/preview"
                self.assertEqual(toolkit_build(repo), ToolkitBuild("dev-abc1234", commit, True))
                run.side_effect = [
                    subprocess.CompletedProcess([], 0, f"{commit}\nHEAD -> refs/heads/main"),
                    subprocess.CompletedProcess([], 0, "1.3.0\n"),
                ]
                self.assertEqual(toolkit_build(repo), ToolkitBuild("v1.3.0+abc1234", commit, True))
                self.assertEqual(run.call_args.args[0][-1], commit)
                run.side_effect = [
                    subprocess.CompletedProcess([], 0, f"{commit}\nHEAD -> refs/heads/main"),
                    subprocess.CalledProcessError(128, "git describe"),
                ]
                self.assertEqual(toolkit_build(repo), ToolkitBuild("main-abc1234", commit, True))
                run.side_effect = FileNotFoundError
                self.assertEqual(toolkit_build(repo), ToolkitBuild("unknown", checkout=True))

    def test_update_check_compares_startup_checkout_to_current_main(self):
        from tui_core import ToolkitBuild, UpdateStatus, check_toolkit_update

        repo = Path("fixture")
        current, main = "a" * 40, "b" * 40
        build = ToolkitBuild(current[:7], current, True)
        with patch("tui_core._github_json", return_value={"object": {"sha": main}}) as github:
            for counts, expected in (
                ("0 4", UpdateStatus("Update available: 4 commits behind main", True)),
                ("2 4", UpdateStatus("Branch differs from main: 4 missing, 2 local", True)),
                ("2 0", UpdateStatus("Includes main plus 2 local commits")),
            ):
                with self.subTest(counts=counts), patch("tui_core._git_output", side_effect=["false", counts]) as git:
                    self.assertEqual(check_toolkit_update(repo, build), expected)
                    git.assert_called_with(repo, "rev-list", "--left-right", "--count", f"{current}...{main}")
            github.assert_called_with("git/ref/heads/main")

        with patch("tui_core._git_output", return_value="true"), patch("tui_core._github_json", side_effect=[
            {"object": {"sha": main}}, {"behind_by": 0, "ahead_by": 4},
        ]) as github:
            self.assertTrue(check_toolkit_update(repo, build).notice)
            github.assert_called_with(f"compare/{current}...{main}?per_page=1")

        with patch("tui_core._github_json", side_effect=OSError):
            self.assertEqual(check_toolkit_update(repo, build), UpdateStatus("Could not check for updates"))

    def test_dev_build_checks_dev_even_when_main_points_at_the_same_commit(self):
        from tui_core import check_toolkit_update, toolkit_build

        commit = "c" * 40
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / ".git").touch()
            refs = "HEAD -> refs/heads/dev, refs/remotes/origin/main"
            with patch("tui_core._git_output", return_value=f"{commit}\n{refs}"):
                build = toolkit_build(repo)
            with patch("tui_core._github_json", return_value={"object": {"sha": commit}}) as github:
                self.assertEqual(check_toolkit_update(repo, build).message, "Up to date with dev")
                github.assert_called_once_with("git/ref/heads/dev")

    def test_update_check_compares_archive_release_versions_numerically(self):
        from tui_core import ToolkitBuild, check_toolkit_update

        with patch("tui_core._github_json", return_value={"tag_name": "1.10.0"}) as github:
            for version, needs_update in (
                ("v1.9.0", True), ("v1.10.0-rc.1", True), ("v1.10.0", False), ("v1.11.0", False),
            ):
                with self.subTest(version=version):
                    self.assertEqual(check_toolkit_update(Path("fixture"), ToolkitBuild(version)).notice, needs_update)
            github.assert_called_with("releases/latest")

    def test_structured_cli_error_shows_actionable_failure(self):
        result = cli_issue_outcome(["Device emulator-5554", "EPLUS_ISSUE:app_missing"], 1)
        self.assertEqual(result.code, "app_missing")
        self.assertIn("Google One", result.instruction)
        self.assertFalse(result.can_review)

    def test_ui_capture_failure_has_restart_guidance_and_never_authorizes_checkout(self):
        for step in (1, 3):
            for result in (runtime_error_outcome("Android UI capture failed", step),
                           cli_issue_outcome(["EPLUS_ISSUE:ui_capture_failed"], step)):
                self.assertEqual(result.code, "ui_capture_failed")
                self.assertIn("restart", result.instruction)
                self.assertIn("Step 1", result.instruction)
                self.assertFalse(result.can_review)
                if step >= 2:
                    self.assertIn("payment history", result.instruction)

    def test_paid_cli_errors_never_authorize_next_and_warn_about_payments(self):
        result = cli_issue_outcome(["EPLUS_ISSUE:offer_query_failed"], 2)
        self.assertFalse(result.can_review)
        self.assertIn("payment history", result.instruction)
        self.assertIsNone(cli_issue_outcome(["EPLUS_ISSUE:checkout_requested"], 2))

    def test_plan_a_only_offers_next_for_a_successful_matching_stage(self):
        report = {"status": "plan_a_review", "stage": "initial"}
        self.assertTrue(outcome_for_stage(2, 0, report).can_review)
        self.assertFalse(outcome_for_stage(3, 0, report).can_review)
        self.assertFalse(outcome_for_stage(2, 1, report).can_review)

    def test_cli_error_rejects_untrusted_text(self):
        self.assertIsNone(cli_issue_outcome(["EPLUS_ISSUE:app_missing private@example.com"], 1))
        self.assertEqual(cli_issue_outcome(["EPLUS_ISSUE:unknown"], 1).title,
                         "Could not complete this step")

    def test_launch_error_has_friendly_title_and_next_action(self):
        for code, phrase in (
            ("launch_failed", "Google Play checkout"),
            ("billing_flow_error", "Google Play"),
            ("activity_lookup_failed", "Google One"),
            ("no_activity", "Google One"),
        ):
            with self.subTest(code=code):
                result = cli_issue_outcome([f"EPLUS_ISSUE:{code}"], 3)
                self.assertIsNotNone(result)
                self.assertIn(phrase, result.title)
                self.assertIn("Google Play", result.instruction)
                self.assertFalse(result.can_review)

    def test_fresh_billing_error_report_is_explained_even_on_nonzero_exit(self):
        report = {"status": "launch_failed"}
        for code in (0, 1):
            with self.subTest(exit_code=code):
                result = outcome_for_stage(3, code, report)
                self.assertEqual(result.code, "launch_failed")
                self.assertIn("Could not open Google Play checkout", result.title)
                self.assertFalse(result.can_review)
        self.assertEqual(report_summary(report), "Could not open Google Play checkout")

    def test_cli_protocol_markers_are_humanized_for_screen_and_debug(self):
        readable = readable_issue_line("EPLUS_ISSUE:launch_failed")
        self.assertIn("Could not open Google Play checkout", readable)
        self.assertIn("Next:", readable)
        self.assertNotIn("EPLUS_ISSUE:", readable)
        self.assertNotIn("launch_failed", readable)
        self.assertEqual(
            readable_issue_line("EPLUS_ISSUE:unknown"),
            "The step could not be completed. Review the status and open technical details.",
        )
        self.assertEqual(readable_issue_line("Normal progress line"), "Normal progress line")
        # Do not accept untrusted or malformed markers containing account data.
        self.assertEqual(
            readable_issue_line("EPLUS_ISSUE:launch_failed person@example.com"),
            "The step could not be completed. Review the status and open technical details.",
        )
    def test_every_known_engine_failure_has_user_guidance(self):
        statuses = (
            "add_account_failed", "add_account_error",
            "payment_method_not_confirmed", "account_unverified",
            "wrong_account", "play_account_switch_failed", "app_not_started",
            "offer_query_failed", "checkout_security_blocked",
            "checkout_not_confirmed", "launch_failed", "billing_flow_error",
            "billing_launch_error", "activity_lookup_failed", "no_activity",
            "subscription_update_unavailable", "ineligible",
            "purchase_unavailable", "today_price_unverified",
            "trial_duration_unverified", "already_subscribed",
            "processing", "backup_payment_methods_prompt",
            "subscribe_button_not_found", "checkout_not_visible",
        )
        for status in statuses:
            with self.subTest(status=status):
                result = outcome_for_stage(3, 0, {"status": status})
                self.assertNotIn("Could not verify this step", result.title)
                self.assertTrue(result.instruction)
                self.assertFalse(result.can_review)
                self.assertNotIn("EPLUS_ISSUE:", result.instruction)
                self.assertNotEqual(report_summary({"status": status}), status)

    def test_startup_debug_does_not_leak_private_paths_or_account_data(self):
        examples = (
            (FileNotFoundError("setup_env.py is missing from C:/Users/private@example.com"),
             "Required toolkit file missing: setup_env.py"),
            (FileNotFoundError("C:/Users/private@example.com/private.json"),
             "A required local file is missing"),
            (PermissionError("Access denied: /Users/private@example.com"),
             "Access denied"),
            (RuntimeError("PowerShell was not found."),
             "PowerShell could not be located"),
            (RuntimeError("Token secret-private@example.com"), "An unexpected startup error"),
        )
        for error, expected in examples:
            with self.subTest(error=type(error).__name__):
                diagnosis = safe_launch_diagnostic(error)
                self.assertIn(expected, diagnosis)
                self.assertNotIn("private@example.com", diagnosis)

    def test_macos_runtime_failures_are_mapped_to_safe_guidance(self):
        examples = {
            "ADB is missing. Install Android SDK Platform-Tools.": "adb_missing",
            "No online Android device. Check adb devices.": "device_missing",
            "Android device changed since Step 1; no checkout started": "device_mismatch",
            "Multiple different Android devices detected. Disconnect extras.": "device_ambiguous",
            "Frida 17.31.0 required (found none).": "frida_missing",
            "Google Play account changed during checks; stop before checkout": "account_mismatch",
            "Google Play account lookup failed; no checkout started": "account_unavailable",
            "Google Play offer listing failed; checkout not started": "offer_query_failed",
            "Step 3 offer 6months-eft has no verified zero-priced first phase.": "offer_not_available",
            "A new matching report was not produced": "report_missing",
            "Android environment checks failed; no checkout started": "environment_failed",
            "Explicit checkout and existing-plan confirmations required": "confirmation_required",
        }
        for error, code in examples.items():
            with self.subTest(code=code):
                result = runtime_error_outcome(error, 3)
                self.assertEqual(result.code, code)
                self.assertTrue(result.title)
                self.assertIn("Google Play", result.instruction) if code not in (
                    "adb_missing", "device_missing", "device_ambiguous", "frida_missing",
                    "confirmation_required",
                ) else None
                self.assertFalse(result.can_review)
        fallback = runtime_error_outcome("Unexpected private error@example.com", 2)
        self.assertEqual(fallback.code, "unknown")
        self.assertNotIn("error@example.com", fallback.instruction)

    def test_macos_tui_marker_round_trip_keeps_device_recovery_guidance(self):
        for message, code in (
            ("No online Android device. Check adb devices.", "device_missing"),
            ("Multiple different Android devices detected. Disconnect extras.", "device_ambiguous"),
        ):
            with self.subTest(code=code):
                native = runtime_error_outcome(message, 1)
                shown = cli_issue_outcome([f"EPLUS_ISSUE:{native.code}"], 1)
                self.assertEqual(shown.code, native.code)
                self.assertEqual(shown.instruction, native.instruction)
                self.assertIn("Android", shown.instruction)
                self.assertNotIn("MuMu", shown.instruction)
                self.assertNotIn("select a serial in the CLI", shown.instruction)
                self.assertFalse(shown.can_review)

    def test_setup_only_when_pinned_frida_is_missing(self):
        with patch("tui_core.importlib.metadata.version", return_value="17.31.0"):
            self.assertFalse(needs_setup())
        with patch("tui_core.importlib.metadata.version", return_value="16.4.0"):
            self.assertTrue(needs_setup())
        from importlib.metadata import PackageNotFoundError
        with patch("tui_core.importlib.metadata.version", side_effect=PackageNotFoundError):
            self.assertTrue(needs_setup())

    def test_step_range(self):
        for step in range(5):
            self.assertEqual(validate_step(step), step)
        for value in (-1, 5, 6, "2", True):
            with self.assertRaises(ValueError):
                validate_step(value)

    def test_dashboard_routes_only_the_selected_plan_a_step(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "run-all.ps1").touch()
            (root / "macos_runner.py").touch()
            (root / "ultra0.py").touch()
            for platform in ("win32", "linux", "darwin"):
                shell = "pwsh" if platform == "win32" else None
                for step, stage in enumerate((None, None, "initial", "add-ultra", "strip-base")):
                    with self.subTest(platform=platform, step=step), patch("tui_core.sys.platform", platform):
                        command = command_for_step(step, root, shell=shell)
                        if step == 0 and shell:
                            self.assertEqual(command[-4:], ["-File", str(root / "run-all.ps1"), "-Step", "0"])
                        elif step == 0:
                            self.assertEqual(command[1:], [str(root / "macos_runner.py"), "--step", "0"])
                        elif step == 1 and platform == "linux":
                            self.assertEqual(command[1:], [str(root / "macos_runner.py"), "--step", "1"])
                        elif step == 1 and platform == "win32":
                            self.assertEqual(command[1:], [str(root / "ultra0.py"), "--catalog-only"])
                        elif step == 1:
                            self.assertEqual(command[1:], [str(root / "ultra0.py"), "--plan", "plana", "--list"])
                        else:
                            self.assertEqual(command[1], str(root / "multiline_ultra.py"))
                            self.assertEqual(command.count("--stage"), 1)
                            self.assertEqual(command[command.index("--stage") + 1], stage)
                        for forbidden in ("-AllStages", "-Force", "--force", "auto"):
                            self.assertNotIn(forbidden, command)

    def test_windows_paid_command_pins_verified_serial(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with patch("tui_core.sys.platform", "win32"):
                command = command_for_step(3, root, account="alice@example.com", device="device-a")
            self.assertEqual(command[1:8], [str(root / "multiline_ultra.py"), "--stage", "add-ultra",
                                           "--expected-account", "alice@example.com", "--expected-device", "device-a"])
            self.assertNotIn("alice", Path(command[-1]).name)
            self.assertNotIn("-Force", command)

    def test_missing_offer_script_fails_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(FileNotFoundError):
                command_for_step(1, Path(folder), shell="pwsh")

    def test_stale_reports_cannot_confirm_old_checkout(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder) / "report"
            p.mkdir()
            f = p / "test.json"
            f.write_text(json.dumps({"status": "checkout_requested", "email": "alice@example.com"}))
            now = time.time()
            import os
            os.utime(f, (now - 600, now - 600))
            self.assertIsNone(read_fresh_report(p, 3, now, expected_account="alice@example.com"))
            result = outcome_for_stage(3, 0, None)
            self.assertFalse(result.can_review)

    def test_recent_previous_report_cannot_authorize_checkout(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder)
            report = p / "account.json"
            report.write_text(json.dumps({"status": "checkout_requested", "email": "alice@example.com"}))
            started_at = time.time()
            # A completed run 0.5 seconds earlier must not be treated as
            # belonging to a new request just because file mtime is recent.
            import os
            os.utime(report, (started_at - 0.5, started_at - 0.5))
            self.assertIsNone(read_fresh_report(p, 3, started_at, expected_account="alice@example.com"))

    def test_conflicting_account_reports_fail_closed(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder)
            started_at = time.time() - 10
            (p / "account-a.json").write_text(
                json.dumps({"status": "checkout_requested", "email": "alice@example.com"}))
            (p / "account-b.json").write_text(
                json.dumps({"status": "checkout_requested", "email": "alice@example.com"}))
            self.assertIsNone(read_fresh_report(
                p, 3, started_at, expected_account="alice@example.com"))
            self.assertFalse(outcome_for_stage(3, 0, None).can_review)

    def test_one_fresh_checkout_report_can_be_reviewed(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder)
            started_at = time.time() - 10
            (p / "account.json").write_text(
                json.dumps({"status": "checkout_requested", "email": "alice@example.com",
                            "sheet": {"confirmed": True, "reason": "zero_today_and_duration_verified"}}))
            report = read_fresh_report(p, 3, started_at, expected_account="alice@example.com")
            self.assertIsNotNone(report)
            self.assertTrue(outcome_for_stage(3, 0, report).can_review)

    def test_foreign_checkout_report_is_never_eligible_for_review(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder)
            (p / "account-foreign.json").write_text(json.dumps({
                "email": "other@example.com", "status": "checkout_requested",
            }))
            started_at = time.time() - 10
            self.assertIsNone(read_fresh_report(
                p, 3, started_at, expected_account="alice@example.com"))
            self.assertIsNone(read_fresh_report(p, 3, started_at))
            # The account matches, but the report belongs to another person.
            self.assertIsNotNone(read_fresh_report(
                p, 3, started_at, expected_account="other@example.com"))

    def test_step_one_remains_account_independent(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder)
            (p / "current.json").write_text(json.dumps({
                "email": "current@device", "status": "listed", "offers": [],
            }))
            self.assertIsNotNone(read_fresh_report(p, 1, time.time() - 10))

    def test_security_block_and_duplicate_cannot_continue(self):
        for reason in ("payment_security_blocked", "already_subscribed",
                       "trial_duration_unverified"):
            result = outcome_for_stage(3, 0, {
                "status": "checkout_not_confirmed", "sheet": {"reason": reason}
            })
            self.assertFalse(result.can_review)

    def test_requested_is_not_claimed_active(self):
        result = outcome_for_stage(3, 0, {
            "status": "checkout_requested",
            "sheet": {"confirmed": True, "reason": "zero_today_and_duration_verified"},
        })
        self.assertTrue(result.can_review)
        self.assertNotIn("activated", result.title.lower())
        self.assertIn("Check Google Play", result.instruction)

    def test_incomplete_or_conflicting_checkout_report_cannot_continue(self):
        for sheet in (
            None,
            {"reason": "purchase_unavailable", "confirmed": True},
            {"reason": "zero_today_and_duration_verified", "confirmed": False},
        ):
            with self.subTest(sheet=sheet):
                result = outcome_for_stage(3, 0, {
                    "status": "checkout_requested", "sheet": sheet,
                })
                self.assertFalse(result.can_review)
                self.assertNotEqual(result.code, "checkout_requested")

    def test_exit_error_never_allows_next(self):
        result = outcome_for_stage(3, 1, {"status": "checkout_requested"})
        self.assertFalse(result.can_review)

    def test_numbered_masked_account_picker_hints(self):
        from tui_core import account_picker_label
        first = account_picker_label("alice@example.com", 1)
        second = account_picker_label("alicia@example.com", 2)
        self.assertNotEqual(first, second)
        self.assertNotIn("alice@example.com", first)
        self.assertNotIn("alicia@example.com", second)

    def test_colliding_picker_hints_and_short_local_parts(self):
        from tui_core import account_picker_options
        options = account_picker_options(["albert@example.com", "allent@example.com"])
        self.assertEqual(len(options), 2)
        self.assertNotEqual(options[0][0].split(". ", 1)[1], options[1][0].split(". ", 1)[1])
        self.assertEqual(account_picker_options(["a@example.com", "ab@example.com"]), [])
        self.assertEqual(mask_email("ab@example.com"), "***@example.com")
        self.assertEqual(account_picker_options(["albert@example.com", "alxert@example.com"]), [])

    def test_redacted_diagnostic_preserves_nonidentity_details(self):
        from tui_core import redact_diagnostic
        self.assertEqual(redact_diagnostic("Account alice@example.com"), "Account [account hidden]")
        self.assertEqual(redact_diagnostic("Device emulator-5554"), "Device [device hidden]")
        self.assertEqual(redact_diagnostic("ADB emulator-5554 ready", "emulator-5554"), "ADB [device hidden] ready")

    def test_account_mask(self):
        self.assertEqual(mask_email("example@gmail.com"), "ex***@gmail.com")
        self.assertEqual(mask_email("invalid"), "Not detected")

    def test_account_runtime_value_registers_scan_child_while_scanning(self):
        import base64
        import tui
        from tui import GoogleAITUI

        payload = base64.b64encode(b'{"status":"ready"}').decode("ascii")
        events = []

        class FakeProc:
            pid = 999
            returncode = 0

            def communicate(self, timeout=None):
                events.append(("communicate", timeout))
                return (f"RUNTIME_RESULT:{payload}\n", "")

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            app.busy = True
            app._scan_kind = "Ultra"
            proc = FakeProc()
            def register(child):
                app._scan_child = child
                events.append(("register", child))

            with patch.object(tui.subprocess, "Popen", return_value=proc) as popen, \
                 patch.object(app, "_register_scan_child", side_effect=register):
                value = app._account_runtime_value("active-play-profile", close_apps=True, scan_owner=True)
            self.assertEqual(value, '{"status":"ready"}')
            self.assertEqual(popen.call_args.kwargs["stdin"], subprocess.DEVNULL)
            self.assertEqual(events[0], ("register", proc))
            self.assertEqual(events[1], ("communicate", 60))
            self.assertEqual(events[2], ("register", None))
            app._scan_child = proc
            with patch.object(tui.subprocess, "run", return_value=subprocess.CompletedProcess(
                    [], 0, f"RUNTIME_RESULT:{payload}\n", "")), \
                 patch.object(app, "_register_scan_child") as register:
                self.assertEqual(app._account_runtime_value("active-play-profile"), '{"status":"ready"}')
            register.assert_not_called()
            self.assertIs(app._scan_child, proc)

    def test_sync_stop_button_states_for_ultra_scan_and_opening(self):
        from tui import GoogleAITUI

        class FakeControl:
            def __init__(self, *, display=True, disabled=False, label=""):
                self.display = display
                self.disabled = disabled
                self.label = label
                self.classes = set()
                self.focused = None
                self.is_mounted = False
                self.focus_calls = 0

            def set_class(self, enabled, name):
                self.classes.add(name) if enabled else self.classes.discard(name)

            def focus(self):
                self.focus_calls += 1

        controls = {
            "#stop": FakeControl(display=False, disabled=True),
            "#ultra_stop": FakeControl(display=False),
            "#ultra_scan_stop": FakeControl(display=False),
            "#ultra_checkout": FakeControl(display=True, label="Run this step"),
            "#stack_pro_step": FakeControl(display=True, label="Run this step"),
            "#footer_run": FakeControl(display=True),
            "#run": FakeControl(display=True),
            "#run_row": FakeControl(display=True),
            "#welcome_panel": FakeControl(display=True),
        }
        screen = FakeControl()
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            app.busy = True
            app._scan_kind = "Ultra"
            app._scan_cancel = False
            app._opening_checkout = None
            controls["#stop"].disabled = False
            controls["#stop"].label = "Stop scan"
            with patch.object(app, "query_one", side_effect=lambda sel, *_: controls[sel]), \
                 patch.object(GoogleAITUI, "screen", new=property(lambda self: screen)):
                app._sync_stop_button()
                self.assertTrue(controls["#ultra_scan_stop"].display)
                self.assertFalse(controls["#ultra_scan_stop"].disabled)
                self.assertEqual(controls["#ultra_scan_stop"].label, "Stop scan")
                self.assertFalse(controls["#ultra_checkout"].display)
                self.assertFalse(controls["#stop"].display)

                app._scan_cancel = True
                controls["#stop"].disabled = True
                app._sync_stop_button()
                self.assertEqual(controls["#ultra_scan_stop"].label, "Stopping...")
                self.assertTrue(controls["#ultra_scan_stop"].disabled)

                app._scan_kind = None
                app._scan_cancel = False
                app._opening_checkout = "Ultra"
                app._sync_stop_button()
                self.assertFalse(controls["#ultra_scan_stop"].display)
                self.assertFalse(controls["#stop"].display)
                self.assertTrue(controls["#ultra_checkout"].display)
                self.assertEqual(controls["#ultra_checkout"].label, "Opening...")

                app.busy = False
                app._opening_checkout = None
                app._sync_stop_button()
                self.assertEqual(controls["#ultra_checkout"].label, "Run this step")



class AccountCommandTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows subprocess environment")
    def test_direct_step_one_uses_dashboard_adb(self):
        from tui import GoogleAITUI

        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / "ultra0.py").touch()
            adb = str(repo / "platform-tools" / "adb.exe")
            app = GoogleAITUI(repo=repo)
            app.current_step = 1
            command = command_for_step(1, repo)
            with patch.dict(os.environ, {"ADB_PATH": ""}), \
                 patch("tui.locate_adb", return_value=adb), \
                 patch("tui.subprocess.Popen") as launch:
                child = launch.return_value.__enter__.return_value
                child.stdout = []
                child.wait.return_value = 0
                self.assertEqual(app._execute(command), 0)
                self.assertEqual(launch.call_args.kwargs["env"]["ADB_PATH"], adb)
                self.assertEqual(os.environ["ADB_PATH"], "")
                self.assertIn("--catalog-only", launch.call_args.args[0])

    def test_windows_paid_step_pins_selected_account(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "run-all.ps1").touch()
            (root / "ultra0.py").touch()
            with patch("tui_core.sys.platform", "win32"):
                cmd = command_for_step(3, root, shell="powershell.exe",
                                       account="selected@example.com", device="fixture-device")
                self.assertEqual(cmd[cmd.index("--expected-account") + 1], "selected@example.com")
                check = command_for_step(1, root, shell="powershell.exe",
                                          account="selected@example.com")
                self.assertNotIn("-Email", check)

    def test_macos_paid_step_pins_selected_account(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "macos_runner.py").touch()
            with patch("tui_core.sys.platform", "darwin"):
                cmd = command_for_step(3, root, account="selected@example.com", device="fixture-device")
                self.assertEqual(cmd[cmd.index("--expected-account") + 1], "selected@example.com")
                self.assertEqual(cmd[cmd.index("--expected-device") + 1], "fixture-device")
                self.assertNotIn("selected", Path(cmd[-1]).name)
                with self.assertRaises(ValueError):
                    command_for_step(3, root, account="selected@example.com")


class TextualSmokeTests(unittest.IsolatedAsyncioTestCase):
    async def test_ultra_shows_the_running_step_and_stop_in_the_workflow_row(self):
        from tui import GoogleAITUI

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            with patch.object(app, "_poll_connection"), patch.object(app, "run_stage") as worker:
                async with app.run_test(size=(90, 20)) as pilot:
                    await pilot.click("#tab_ultra")
                    await pilot.pause()
                    if not app.advanced_visible:
                        app.advanced_pressed()
                    await pilot.pause()
                    app._start(3, False, active_profile=("test@example.invalid", "emulator-5554"))
                    await pilot.pause()
                    self.assertTrue(app.query_one("#stage_3").has_class("running"))
                    self.assertIn("2 · Running", str(app.query_one("#stage_3").render()))
                    self.assertFalse(app.query_one("#stage_2").has_class("verified"))
                    self.assertIn("Ultra Step 2 · Add Ultra", str(app.query_one("#active_step").render()))
                    self.assertEqual(app.query_one("#ultra_stop").region.y, app.query_one("#step").region.y)
                    self.assertFalse(app.query_one("#stop").display)
                    self.assertTrue(app.query_one("#step").disabled)
                    self.assertTrue(app.query_one("#choose_account").disabled)
                    worker.assert_called_once_with(3)

    async def test_catalog_button_reads_only_the_childs_result(self):
        from textual.widgets import Static
        from tui import GoogleAITUI

        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / "ultra0.py").touch()
            reports = repo / "ultra0-report"
            reports.mkdir()
            (reports / "current.json").write_text('{"status":"ui_capture_failed"}', encoding="utf-8")
            app = GoogleAITUI(repo=repo)
            app.linux_mode = app.macos_mode = app.native_mode = False
            result_paths = []
            report = {
                "status": "listed", "account_binding_verified": False,
                "offers": [{"product": "g1.30gb", "id": "", "base_plan": "monthly",
                            "micros": "1000000", "period": "P1M"}],
            }

            def invoke(command):
                self.assertIn("--catalog-only", command)
                result = Path(command[command.index("--result-file") + 1])
                result_paths.append(result)
                result.write_text(json.dumps(report), encoding="utf-8")
                return 0

            with patch.object(app, "_poll_connection"), \
                 patch.object(app, "_execute", side_effect=invoke), \
                 patch("tui.needs_setup", return_value=False), \
                 patch("tui_core.sys.platform", "win32"):
                async with app.run_test(size=(110, 35)) as pilot:
                    await pilot.click("#quickstart")
                    await app.workers.wait_for_complete()
                    self.assertEqual(app._last_outcome.code, "listed")
                    self.assertIn("1 offers returned", str(app.query_one("#step_result", Static).render()))
                    self.assertFalse(app._offer_check_ready)
            self.assertEqual(len(result_paths), 1)
            self.assertFalse(result_paths[0].exists())

    def setUp(self):
        # These regression tests exercise the Windows frontend even when CI
        # itself runs on Linux. The Linux route has dedicated test_linux.py.
        platform_patcher = patch("tui.sys.platform", "win32")
        platform_patcher.start()
        self.addCleanup(platform_patcher.stop)
        # Smoke tests must not depend on host ADB state or a five-second timer.
        from tui import GoogleAITUI
        patcher = patch.object(GoogleAITUI, "_poll_connection")
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_header_clock_shows_local_date_time_and_utc_offset(self):
        from datetime import datetime, timedelta, timezone
        from tui import GoogleAITUI, LocalClock
        from tui_core import ToolkitBuild

        local_zone = timezone(timedelta(hours=7))
        for size in ((44, 20), (58, 20), (77, 20), (78, 20), (90, 20), (110, 35)):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as directory:
                with patch("tui.toolkit_build", return_value=ToolkitBuild("v2.0.0")):
                    app = GoogleAITUI(repo=Path(directory))
                with patch("tui.datetime") as host_time:
                    host_time.now.return_value.astimezone.return_value = datetime(
                        2026, 11, 25, 23, 59, 59, tzinfo=local_zone,
                    )
                    async with app.run_test(size=size) as pilot:
                        await pilot.pause()
                        clock = app.query_one(LocalClock)
                        self.assertEqual(str(clock.render()), "25/11/2026 23:59:59 UTC+07:00")
                        self.assertGreaterEqual(clock.region.width, len(str(clock.render())))
                        title = app.query_one("#dashboard_title")
                        self.assertEqual(str(title.render()), "ePlus AI Toolkit · v2.0.0")
                        self.assertEqual(app.title, str(title.render()))
                        self.assertGreaterEqual(title.region.width, len(str(title.render())))
                        if size[0] < 57:
                            self.assertEqual(title.region.bottom, clock.region.y)
                        else:
                            self.assertLessEqual(title.region.right, clock.region.x)
                        link = app.query_one("#play_subscriptions")
                        if size[0] < 78:
                            self.assertEqual(link.region.y, clock.region.bottom)
                        else:
                            self.assertEqual(link.region.y, clock.region.y)
                            self.assertLessEqual(clock.region.right, link.region.x)
                        self.assertLessEqual(link.region.right, size[0])
                        host_time.now.return_value.astimezone.return_value = datetime(
                            2026, 11, 26, tzinfo=local_zone,
                        )
                        clock.update_time()
                        self.assertEqual(str(clock.render()), "26/11/2026 00:00:00 UTC+07:00")

    async def test_mode_refresh_ignores_unmounted_widgets(self):
        from tui import GoogleAITUI

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            async with app.run_test(size=(90, 20)):
                # A delayed Select.Changed event can arrive during shutdown
                # after Textual has removed its widgets.
                with patch.object(app, "query", return_value=[]):
                    app._update_run_mode()

    async def test_choose_account_requires_new_read_only_check(self):
        from textual.widgets import Select
        from tui import AccountPicker, GoogleAITUI

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            async with app.run_test(size=(110, 35)) as pilot:
                app._offer_check_ready = True
                app._offer_ready_account = "old@example.com"
                app._account_candidates_loaded(["first@example.com", "second@example.com"])
                await pilot.pause()
                self.assertIsInstance(app.screen, AccountPicker)
                app.screen.query_one("#account_choice", Select).value = "second@example.com"
                await pilot.click("#account_accept")
                await pilot.pause()
                self.assertEqual(app._selected_account, "second@example.com")
                self.assertFalse(app._offer_check_ready)
                self.assertIsNone(app._offer_ready_account)

    async def test_account_picker_close_preserves_completed_lookup_status(self):
        from textual.widgets import Static
        from tui import AccountPicker, GoogleAITUI

        cases = ((None, "Account list unavailable"), ([], "No Android accounts detected"),
                 (["first@example.com"], "Account lookup complete"))
        for accounts, expected in cases:
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as directory:
                app = GoogleAITUI(repo=Path(directory))
                async with app.run_test(size=(110, 35)) as pilot:
                    app._set_status("Reading Android accounts...")
                    app._account_candidates_loaded(accounts, "emulator-5554")
                    await pilot.pause()
                    self.assertIsInstance(app.screen, AccountPicker)
                    self.assertTrue(await pilot.click("#account_cancel"))
                    await pilot.pause()
                    self.assertIn(expected, str(app.query_one("#state", Static).render()))
                    self.assertFalse(app._accounts_loading)

    async def test_manage_accounts_opens_settings_and_requires_fresh_offer_check(self):
        from device_diagnostics import ConnectionStatus
        from textual.widgets import Button
        from tui import AccountPicker, GoogleAITUI, SetupNotice

        for size in ((58, 20), (90, 20), (110, 35)):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as directory:
                app = GoogleAITUI(repo=Path(directory))
                async with app.run_test(size=size) as pilot:
                    serial = "emulator-5554"
                    app._connection_state = ConnectionStatus("connected", (serial,))
                    app._offer_check_ready = True
                    app._offer_ready_device = serial
                    app._selected_account = app._verified_account = app._offer_ready_account = "old@example.com"
                    app.sequence = True
                    self.assertFalse(app.query("#account_remove"))
                    with patch.object(app, "_account_runtime_value", return_value="opened") as lookup:
                        app._account_candidates_loaded(None, serial)
                        await pilot.pause()
                        self.assertIsInstance(app.screen, AccountPicker)
                        self.assertFalse(app.screen.query("#account_accept"))
                        self.assertTrue(await pilot.click("#account_remove"))
                        await app.workers.wait_for_complete()
                    await pilot.pause()
                    lookup.assert_called_once_with("android-account-settings-connected", serial, timeout=35)
                    self.assertIsInstance(app.screen, SetupNotice)
                    self.assertEqual(str(app.screen.query_one("#notice_close", Button).label), "Done managing")
                    self.assertTrue(app.query_one("#quickstart", Button).disabled)
                    with patch.object(app, "run_stage") as run:
                        app._start(1, False)
                        run.assert_not_called()
                    self.assertTrue(await pilot.click("#notice_close"))
                    await pilot.pause()
                    self.assertFalse(app.query_one("#quickstart", Button).disabled)
                    self.assertFalse(app._offer_check_ready)
                    self.assertIsNone(app._offer_ready_device)
                    self.assertIsNone(app._offer_ready_account)
                    self.assertIsNone(app._selected_account)
                    self.assertIsNone(app._verified_account)
                    self.assertFalse(app.sequence)

    async def test_manage_accounts_explains_multiple_devices_and_rejects_running_stage(self):
        from tui import GoogleAITUI, SetupNotice

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            async with app.run_test(size=(90, 20)) as pilot:
                with patch.object(app, "_account_runtime_value", return_value="multiple_devices") as lookup:
                    with patch.object(app, "busy", True):
                        app._manage_android_accounts("")
                        lookup.assert_not_called()
                    app._account_candidates_loaded([])
                    await pilot.pause()
                    self.assertTrue(await pilot.click("#account_remove"))
                    await app.workers.wait_for_complete()
                await pilot.pause()
                self.assertIsInstance(app.screen, SetupNotice)
                self.assertIn("only the intended MuMu device", app.screen.instruction)
                self.assertTrue(await pilot.click("#notice_close"))
                await pilot.pause()
                self.assertFalse(app._diagnosing)

    async def test_selected_account_must_match_read_only_check(self):
        from tui import GoogleAITUI

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            async with app.run_test(size=(110, 35)):
                app._selected_account = "second@example.com"
                app._checked_device = "emulator-5554"
                app._verified_account = "first@example.com"
                app._finished(1, Outcome("listed", "Offers listed", "Review first phase."), {
                    "status": "listed", "detected_play_account": "first@example.com",
                    "offers": [{"id": "6months-eft", "micros": "0"}],
                })
                self.assertFalse(app._offer_check_ready)
                self.assertIsNone(app._offer_ready_account)

    async def test_offer_browsing_does_not_gate_step_selection(self):
        from textual.widgets import Button, Select, Static
        from tui import GoogleAITUI

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            app.windows_mode = False
            async with app.run_test(size=(110, 35)) as pilot:
                app.query_one("#step", Select).value = 3
                # The Select.Changed message may be queued behind layout
                # events on Windows. Synchronize the guard deterministically
                # before asserting a state transition caused by the selector.
                app._update_run_mode()
                await pilot.pause()
                self.assertEqual(app.query_one("#step", Select).value, 3)
                self.assertFalse(app.query_one("#run", Button).disabled)

                # Read-only results remain useful but are not a UI gate.
                app._checked_device = "emulator-5554"
                app._verified_account = "first@example.com"
                app._selected_account = "first@example.com"
                from device_diagnostics import ConnectionStatus
                app._connection_state = ConnectionStatus("connected", ("emulator-5554",))
                app._finished(1, Outcome("listed", "Offers listed", "Review first phase."), {
                    "status": "listed",
                    "detected_play_account": "first@example.com",
                    "offers": [{"id": "12months-eft", "micros": "0"}],
                })
                await pilot.pause()
                self.assertTrue(app._offer_check_ready)
                self.assertEqual(app._offer_ready_account, "first@example.com")
                self.assertEqual(app._offer_ready_device, "emulator-5554")
                if app.screen is not app:
                    app.screen.dismiss(False)
                    await pilot.pause()

                for step in (2, 3, 4):
                    with self.subTest(step=step):
                        app.query_one("#step", Select).value = step
                        # Apply the selection before reading derived widget state,
                        # independent of queued Select.Changed/layout events.
                        app._update_run_mode()
                        await pilot.pause()
                        self.assertEqual(app.query_one("#step", Select).value, step)
                        self.assertFalse(app.query_one("#run", Button).disabled)
                        hint = str(app.query_one("#mode_hint", Static).render())
                        self.assertIn("Each paid run checks the device, Play account and offer", hint)
                        self.assertIn("before checkout", hint)
                        if step == 3:
                            self.assertIn("existing 30 GB + Gmail Add-on bundle", hint)
                        else:
                            self.assertNotIn("existing 30 GB + Gmail Add-on bundle", hint)

                # A paid stage may fail before its runner emits fresh account
                # details. That uncertainty is not evidence of a changed
                # account: leave all choices open and let the NEXT paid run
                # revalidate the identity/offer before billing.
                app.current_step = 2
                app._checked_device = None
                app._verified_account = None
                app._finished(2, Outcome("tool_error", "Step failed", "Review Google Play."), None)
                await pilot.pause()
                self.assertTrue(app._offer_check_ready)
                for step in (2, 3, 4):
                    with self.subTest(step_after_failure=step):
                        app.query_one("#step", Select).value = step
                        app._update_run_mode()
                        await pilot.pause()
                        self.assertEqual(app.query_one("#step", Select).value, step)
                        self.assertFalse(app.query_one("#run", Button).disabled)

    async def test_native_identity_failure_clears_binding_without_hiding_steps(self):
        from textual.widgets import Button, Select
        from tui import GoogleAITUI

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            app.windows_mode = False
            async with app.run_test(size=(110, 35)) as pilot:
                app._offer_check_ready = True
                app._offer_ready_device = "emulator-5554"
                app._offer_ready_account = "first@example.com"
                app.current_step = 3
                app._finished(3, Outcome("account_mismatch",
                                         "Wrong account", "Check Play Store."), None)
                self.assertFalse(app._offer_check_ready)
                self.assertIsNone(app._offer_ready_account)
                for step in (2, 3, 4):
                    app.query_one("#step", Select).value = step
                    app._update_run_mode()
                    self.assertFalse(app.query_one("#run", Button).disabled)
                with patch.object(app, "run_stage") as run:
                    app._start(3, False)
                    run.assert_not_called()

    async def test_paid_retry_rejects_verified_device_replacement(self):
        from textual.widgets import Static
        from device_diagnostics import ConnectionStatus
        from tui import Approval, GoogleAITUI

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            app.windows_mode = False
            async with app.run_test(size=(110, 35)):
                app._offer_check_ready = True
                app._offer_ready_device = "device-a"
                app._offer_ready_account = "alice@example.com"
                app._connection_state = ConnectionStatus("connected", ("device-b",))
                app._confirm_stage(3, False)
                self.assertFalse(app._offer_check_ready)
                self.assertNotIsInstance(app.screen, Approval)
                self.assertIn("device changed", app.query_one("#state", Static).render().plain.lower())
                app._start(3, False)
                self.assertFalse(app.busy)

    async def test_failed_paid_stage_can_retry_only_on_same_account_and_device(self):
        from tui import Approval, GoogleAITUI

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            async with app.run_test(size=(110, 35)) as pilot:
                app._offer_check_ready = True
                app._offer_ready_account = "first@example.com"
                app._offer_ready_device = "emulator-5554"
                app._verified_account = "first@example.com"
                app._checked_device = "emulator-5554"
                app.current_step = 3
                app._finished(3, Outcome("purchase_unavailable",
                                         "Purchase unavailable", "Check Google Play."), {
                    "status": "purchase_unavailable",
                })
                self.assertTrue(app._offer_check_ready)
                app._confirm_stage(3, False)
                await pilot.pause()
                self.assertIsInstance(app.screen, Approval)
                self.assertIn("RETRY SAFETY", app.screen.message_text)

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            async with app.run_test(size=(110, 35)):
                app._offer_check_ready = True
                app._offer_ready_account = "first@example.com"
                app._offer_ready_device = "emulator-5554"
                app._verified_account = "other@example.com"
                app._checked_device = "emulator-5554"
                app._finished(3, Outcome("purchase_unavailable",
                                         "Purchase unavailable", "Check Google Play."), None)
                self.assertFalse(app._offer_check_ready)

    async def test_start_screen_shows_status_and_primary_action(self):
        from tui import GoogleAITUI
        for size in ((90, 20), (110, 35)):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as directory:
                app = GoogleAITUI(repo=Path(directory))
                async with app.run_test(size=size) as pilot:
                    await pilot.pause()
                    status = app.query_one("#status_panel").region
                    state = app.query_one("#state").region
                    action = app.query_one("#quickstart").region
                    self.assertGreaterEqual(state.y, status.y)
                    self.assertLessEqual(state.bottom, status.bottom - 1)
                    self.assertGreaterEqual(action.y, 0)
                    self.assertLessEqual(action.bottom, size[1])
    async def test_checkout_dialog_fits_compact_terminal(self):
        from tui import GoogleAITUI, Approval
        for size in ((90, 20), (60, 20), (110, 35), (155, 40)):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as directory:
                app = GoogleAITUI(repo=Path(directory))
                async with app.run_test(size=size) as pilot:
                    app._offer_check_ready = True
                    app._offer_ready_account = "selected@example.test"
                    app._offer_ready_device = "emulator-5554"
                    app._confirm_stage(4 if size[1] >= 35 else 2, False)
                    await pilot.pause()
                    self.assertIsInstance(app.screen, Approval)
                    card = app.screen.query_one("#approval_card").region
                    self.assertGreaterEqual(card.y, 0)
                    self.assertLessEqual(card.bottom, size[1])
                    for selector in ("#cancel", "#approve", "#approval_scroll"):
                        region = app.screen.query_one(selector).region
                        self.assertGreaterEqual(region.y, card.y)
                        self.assertLessEqual(region.bottom, card.bottom)
                    if size[1] >= 35:
                        message = app.screen.query_one("#approval_message").region
                        actions = app.screen.query_one("#approval_actions").region
                        self.assertLessEqual(actions.y - message.bottom, 2)
    async def test_step_picker_defaults_to_one_step_and_hides_extra_options(self):
        from textual.widgets import Button, Select
        from tui import GoogleAITUI
        for size in ((110, 35), (90, 20)):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as directory:
                app = GoogleAITUI(repo=Path(directory))
                with patch.object(GoogleAITUI, "_confirm_stage") as confirm:
                    async with app.run_test(size=size) as pilot:
                        await pilot.click("#tab_ultra")
                        await pilot.pause()
                        if not app.advanced_visible:
                            app.advanced_pressed()
                        await pilot.pause()
                        # Windows runners can need several refreshes for the
                        # deferred scroll and layout to settle.
                        for _ in range(30):
                            await pilot.pause(0.1)
                            viewport = app.query_one("#results").region
                            if all(viewport.y <= app.query_one(q).region.y and
                                   app.query_one(q).region.bottom <= viewport.bottom
                                   for q in ("#step", "#run")):
                                break
                        self.assertFalse(app.query("#mode_field, #mode"))
                        self.assertTrue(app.query_one("#step", Select).display)
                        viewport = app.query_one("#results").region
                        for selector in ("#step", "#run"):
                            region = app.query_one(selector).region
                            self.assertGreaterEqual(region.y, viewport.y)
                            self.assertLessEqual(region.bottom, viewport.bottom)
                        self.assertIn("Run this step", str(app.query_one("#run", Button).label))
                        app.selected_pressed()
                        confirm.assert_called_with(2, False)

    async def test_ultra_run_layout_and_responsive_hint(self):
        from tui import GoogleAITUI
        for size in ((110, 35), (90, 20)):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as directory:
                app = GoogleAITUI(repo=Path(directory))
                with patch.object(GoogleAITUI, "_confirm_stage"):
                    async with app.run_test(size=size) as pilot:
                        await pilot.click("#tab_ultra")
                        await pilot.pause()
                        if not app.advanced_visible:
                            app.advanced_pressed()
                        await pilot.pause()
                        for _ in range(30):
                            await pilot.pause(0.1)
                            viewport = app.query_one("#results").region
                            run = app.query_one("#run").region
                            if run.height and viewport.y <= run.y and run.bottom <= viewport.bottom:
                                break
                        step = app.query_one("#step").region
                        hint = app.query_one("#mode_hint")
                        self.assertGreater(step.height, 0)
                        self.assertGreater(run.height, 0)
                        self.assertGreaterEqual(run.x, step.right)
                        self.assertGreaterEqual(run.y, viewport.y)
                        self.assertLessEqual(run.bottom, viewport.bottom)
                        if size[1] >= 27:
                            self.assertTrue(hint.display)
                            self.assertGreaterEqual(hint.region.y, run.bottom)
                            self.assertLessEqual(hint.region.bottom, viewport.bottom)
                        else:
                            self.assertFalse(hint.display)

    async def test_connection_monitor_warns_once_and_recovers_without_unlocking_checkout(self):
        from tui import GoogleAITUI, ConnectionNotice
        from device_diagnostics import ConnectionStatus
        from textual.widgets import Static
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            async with app.run_test(size=(110, 35)) as pilot:
                app._offer_check_ready = True
                app._connection_polled(ConnectionStatus("disconnected"))
                await pilot.pause()
                self.assertIsInstance(app.screen, ConnectionNotice)
                card = app.screen.query_one("#notice_card").region
                self.assertGreater(card.x, 0)
                self.assertGreater(card.y, 0)
                self.assertFalse(app._offer_check_ready)
                app._connection_polled(ConnectionStatus("disconnected"))
                await pilot.pause()
                self.assertIsInstance(app.screen, ConnectionNotice)
                app._connection_polled(ConnectionStatus("connected", ("emulator-5554",)))
                await pilot.pause()
                self.assertNotIsInstance(app.screen, ConnectionNotice)
                self.assertFalse(app._offer_check_ready)
                self.assertIn("connected", str(app.query_one("#device", Static).render()).lower())

    async def test_startup_without_android_shows_notice_once_until_connection_changes(self):
        from device_diagnostics import ConnectionStatus
        from textual.widgets import Button
        from tui import ConnectionNotice, GoogleAITUI

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory), startup_probe=True)
            async with app.run_test(size=(90, 20)) as pilot:
                disconnected = ConnectionStatus("disconnected")
                app._connection_polled(disconnected, app._connection_generation, startup=True)
                await pilot.pause()
                self.assertIsInstance(app.screen, ConnectionNotice)
                self.assertEqual(app.screen.notice_title, "Android is not connected")
                self.assertFalse(app.screen.query_one("#connection_start_mumu", Button).disabled)
                self.assertTrue(await pilot.click("#notice_close"))
                await pilot.pause()

                app._connection_polled(disconnected, app._connection_generation)
                await pilot.pause()
                self.assertNotIsInstance(app.screen, ConnectionNotice)

                with patch.object(app, "discover_account_candidates"):
                    app._connection_polled(ConnectionStatus("connected", ("emulator-5554",)))
                app._connection_polled(disconnected, app._connection_generation)
                await pilot.pause()
                self.assertIsInstance(app.screen, ConnectionNotice)
                self.assertFalse(app._offer_check_ready)

    async def test_connection_results_are_ignored_during_checkout(self):
        from tui import GoogleAITUI
        from device_diagnostics import ConnectionStatus
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            async with app.run_test(size=(110, 35)):
                app.busy = True
                app.current_step = 2
                app._offer_check_ready = True
                app._connection_polled(ConnectionStatus("disconnected"))
                self.assertTrue(app._offer_check_ready)
                self.assertIsNone(app._connection_state)

    async def test_stale_poll_from_before_stage_cannot_erase_fresh_readiness(self):
        from tui import GoogleAITUI, SetupNotice, ConnectionNotice
        from device_diagnostics import ConnectionStatus
        from tui_core import Outcome

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            async with app.run_test(size=(110, 35)) as pilot:
                old_generation = app._connection_generation
                app._connection_polling = True
                with patch.object(GoogleAITUI, "run_stage"):
                    app._start(1, False)
                    app._received("Device emulator-5554")
                    app._verified_account = "test@example.com"
                    app._finished(1, Outcome("listed", "Offers loaded", "Review"), {
                        "offers": [{"id": "12months-eft", "micros": "0"}],
                        "detected_play_account": "test@example.com",
                    })
                await pilot.pause()
                self.assertIsInstance(app.screen, SetupNotice)
                await pilot.click("#notice_close")
                await pilot.pause()
                app._connection_polled(ConnectionStatus("disconnected"), old_generation)
                self.assertTrue(app._offer_check_ready)
                self.assertNotIsInstance(app.screen, ConnectionNotice)
                self.assertEqual(app._connection_state.devices, ("emulator-5554",))

    async def test_stale_poll_from_before_diagnosis_is_ignored(self):
        from tui import GoogleAITUI, ConnectionNotice
        from device_diagnostics import ConnectionStatus

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            async with app.run_test(size=(110, 35)):
                old_generation = app._connection_generation
                app._connection_polling = True
                with patch.object(GoogleAITUI, "inspect_android_connection"):
                    app.diagnose_pressed()
                app._diagnosing = False
                app._connection_polled(ConnectionStatus("disconnected"), old_generation)
                self.assertIsNone(app._connection_state)
                self.assertNotIsInstance(app.screen, ConnectionNotice)

    async def test_step_one_ready_device_survives_first_postcheck_poll(self):
        from tui import GoogleAITUI, SetupNotice
        from device_diagnostics import ConnectionStatus
        from tui_core import Outcome

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            async with app.run_test(size=(110, 35)) as pilot:
                app._connection_state = ConnectionStatus("connected", ("emulator-5554",))
                app._received("Device emulator-5556")
                app._verified_account = "test@example.com"
                app._finished(1, Outcome("listed", "Offers loaded", "Review"), {
                    "offers": [{"id": "12months-eft", "micros": "0"}],
                    "detected_play_account": "test@example.com",
                })
                await pilot.pause()
                self.assertIsInstance(app.screen, SetupNotice)
                await pilot.click("#notice_close")
                await pilot.pause()
                self.assertEqual(app._offer_ready_device, "emulator-5556")
                app._connection_polled(ConnectionStatus("connected", ("emulator-5556",)))
                self.assertTrue(app._offer_check_ready)
                app._connection_polled(ConnectionStatus("connected", ("emulator-5558",)))
                self.assertFalse(app._offer_check_ready)
                self.assertIsNone(app._offer_ready_device)

    async def test_application_branding(self):
        from tui import GoogleAITUI
        self.assertEqual(GoogleAITUI.TITLE, "ePlus AI Toolkit")
        self.assertEqual(GoogleAITUI.SUB_TITLE, "ePlus.DEV")

    async def test_footer_groups_controls_left_and_support_links_right(self):
        from textual.widgets import Button, Link, RichLog
        from tui import GoogleAITUI

        for size in ((110, 35), (90, 20), (67, 20), (58, 20), (44, 20)):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as directory:
                app = GoogleAITUI(repo=Path(directory))
                with patch("tui.subprocess.Popen") as launch, patch.object(app, "open_url") as open_url:
                    async with app.run_test(size=size) as pilot:
                        await pilot.pause()
                        footer = app.query_one("#dashboard_footer")
                        actions = list(footer.query_one("#footer_actions").children)
                        self.assertEqual([widget.id for widget in actions],
                                         ["debug", "footer_run", "exit"])
                        support = footer.query_one("#footer_support")
                        channel = support.query_one("#announcements_link", Link)
                        chat = support.query_one("#chat_link", Link)
                        self.assertEqual((channel.text, channel.url),
                                         ("Announcements", "https://t.me/eplus_news"))
                        self.assertEqual((chat.text, chat.url),
                                         ("Group Chat", "https://t.me/+Qhyc6jQvh0xlYjI1"))
                        self.assertEqual(chat.region.right, footer.content_region.right)
                        self.assertEqual(chat.region.bottom, size[1])
                        if size[0] < 67:
                            self.assertEqual(actions[-1].region.bottom, channel.region.y)
                        else:
                            self.assertEqual(actions[-1].region.y, channel.region.y)
                            self.assertLess(actions[-1].region.right, support.region.x)
                        for widget in actions:
                            self.assertTrue(footer.content_region.contains_region(widget.region))
                        for left, right in zip(actions, actions[1:]):
                            self.assertEqual(right.region.x - left.region.right, 1)
                        debug = footer.query_one("#debug", Button)
                        self.assertEqual(str(debug.label), "D Debug")
                        await pilot.click("#debug")
                        self.assertTrue(app.query_one("#debug_log", RichLog).display)
                        await pilot.press("d")
                        self.assertFalse(app.query_one("#debug_log", RichLog).display)
                        self.assertEqual(str(debug.label), "D Debug")
                        self.assertTrue(await pilot.click("#announcements_link"))
                        chat.focus()
                        await pilot.press("enter")
                        self.assertEqual(open_url.call_args_list, [call(channel.url), call(chat.url)])
                    launch.assert_not_called()

    async def test_update_status_is_shown_without_disabling_run_controls(self):
        from textual.widgets import Button
        from tui import GoogleAITUI
        from tui_core import ToolkitBuild, UpdateStatus

        build = ToolkitBuild("aaaaaaa", "a" * 40, True)
        status = UpdateStatus("Update available: 4 commits behind main", True)
        with tempfile.TemporaryDirectory() as directory, patch("tui.toolkit_build", return_value=build):
            app = GoogleAITUI(repo=Path(directory), startup_probe=True)
            with patch("tui.check_toolkit_update", return_value=status) as check, patch.object(app, "notify") as notify:
                async with app.run_test(size=(90, 20)):
                    await app.workers.wait_for_complete()
                    check.assert_called_once_with(app.repo, build)
                    self.assertEqual(str(app.update_status.render()), status.message)
                    notify.assert_any_call(status.message, title="Toolkit update")
                    self.assertFalse(app.query_one("#quickstart", Button).disabled)

    async def test_settings_reload_is_visible_without_help_or_credit_row(self):
        import sys
        from textual.widgets import Button
        from tui import GoogleAITUI

        for size in ((44, 20), (90, 20), (110, 35)):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as directory:
                app = GoogleAITUI(repo=Path(directory))
                with patch("tui.os.execv") as restart:
                    async with app.run_test(size=size) as pilot:
                        self.assertFalse(app.query("#nav_help, #credit"))
                        await pilot.press("?")
                        self.assertFalse(app.query("#nav_help, #credit"))
                        await pilot.pause()
                        reload = app.query_one("#settings_group #reload", Button)
                        self.assertTrue(reload.visible)
                        self.assertFalse(reload.disabled)
                        self.assertFalse(app.busy or app._diagnosing or app._accounts_loading)
                        self.assertTrue(await pilot.click("#reload"))
                        # A mouse click queues Button.Pressed; slow Windows CI
                        # may return before the application dispatches it.
                        for _ in range(40):
                            if restart.called:
                                break
                            await pilot.pause(0.05)
                        restart.assert_called_once_with(
                            sys.executable, [sys.executable, str(app.repo / "tui.py")],
                        )

    async def test_play_subscriptions_link_is_visible_and_opens_on_request(self):
        from textual.widgets import Link
        from tui import GoogleAITUI

        url = "https://play.google.com/store/account/subscriptions"
        for size in ((58, 20), (90, 20), (110, 35)):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as directory:
                app = GoogleAITUI(repo=Path(directory))
                with patch.object(app, "open_url") as open_url:
                    async with app.run_test(size=size) as pilot:
                        await pilot.pause()
                        link = app.query_one("#play_subscriptions", Link)
                        support = app.query_one("#announcements_link", Link)
                        self.assertEqual(link.url, url)
                        self.assertLess(link.region.y, support.region.y)
                        self.assertLessEqual(link.region.right, size[0])
                        self.assertGreaterEqual(link.region.width, len(link.text))
                        open_url.assert_not_called()
                        link.focus()
                        await pilot.press("enter")
                        open_url.assert_called_once_with(url)
                        open_url.reset_mock()
                        self.assertTrue(await pilot.click("#play_subscriptions"))
                        open_url.assert_called_once_with(url)

    async def test_tui_loads_without_starting_any_checkout(self):
        from textual.widgets import Button, Select, Static
        from tui import GoogleAITUI

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory), selected_step=3)
            with patch("tui.subprocess.Popen") as popen:
                async with app.run_test(size=(110, 35)) as pilot:
                    self.assertEqual(app.query_one("#step", Select).value, 3)
                    self.assertIn("Ready", str(app.query_one("#state", Static).render()))
                    self.assertTrue(app.query_one("#next", Button).disabled)
                    await pilot.press("d")
                    self.assertTrue(app.debug_visible)
                popen.assert_not_called()

    async def test_first_run_shows_clear_workflow_mode(self):
        from textual.widgets import Button, Select, Static
        from tui import GoogleAITUI
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            with patch("tui.subprocess.Popen") as popen:
                async with app.run_test(size=(90, 20)) as pilot:
                    self.assertFalse(app.query_one("#workflow_actions").display)
                    self.assertTrue(app.query_one("#quickstart", Button).display)
                    self.assertEqual(app.query_one("#step", Select).value, 2)
                    self.assertFalse(app.query_one("#stop", Button).display)
                    self.assertFalse(app.query_one("#next", Button).display)
                    self.assertIn("Run this step", str(app.query_one("#run", Button).label))
                popen.assert_not_called()

    async def test_run_controls_use_wide_content_not_sidebar(self):
        from textual.widgets import Button, Select
        from tui import GoogleAITUI

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            with patch("tui.subprocess.Popen") as popen:
                async with app.run_test(size=(110, 35)) as pilot:
                    await pilot.pause()
                    await pilot.click("#tab_ultra")
                    await pilot.pause()
                    if not app.advanced_visible:
                        app.advanced_pressed()
                    await pilot.pause()
                    area = app.query_one("#welcome_panel").region
                    for selector in ("#step", "#run"):
                        widget = app.query_one(selector)
                        self.assertTrue(area.contains_region(widget.region))
                        self.assertGreater(widget.region.width, 15)
                    self.assertFalse(app.query("#mode_field, #mode"))
                popen.assert_not_called()

    async def test_compact_run_controls_remain_visible(self):
        from tui import GoogleAITUI
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            async with app.run_test(size=(90, 20)) as pilot:
                await pilot.pause()
                self.assertTrue(app.query_one("#quickstart").display)
                self.assertFalse(app.query_one("#workflow_actions").display)
                self.assertGreater(app.query_one("#quickstart").region.width, 15)
                self.assertGreater(app.query_one("#status_panel").region.height, 3)

    async def test_normal_run_and_explicit_sequence_route_to_selected_step(self):
        from textual.widgets import Select
        from tui import GoogleAITUI

        for sequence in (False, True):
            with self.subTest(sequence=sequence), tempfile.TemporaryDirectory() as directory:
                app = GoogleAITUI(repo=Path(directory), start_sequence=sequence)
                with patch.object(app, "_confirm_stage") as confirm, patch.object(app, "_poll_connection"):
                    async with app.run_test(size=(110, 35)) as pilot:
                        await pilot.pause()
                        if not sequence:
                            self.assertTrue(await pilot.click("#tab_ultra"))
                            await pilot.pause()
                            if not app.advanced_visible:
                                app.advanced_pressed()
                            await pilot.pause()
                            await pilot.pause()
                        self.assertTrue(app.query_one("#welcome_panel").display)
                        app.query_one("#step", Select).value = 3
                        await self._click_ultra_run(pilot, open_tab=False)
                        await pilot.pause()
                        confirm.assert_called_once_with(3, sequence)

    async def test_new_run_clears_stale_debug_and_device_account_cards(self):
        from textual.widgets import Button, RichLog, Static
        from tui import GoogleAITUI

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            with patch.object(GoogleAITUI, "run_stage"):
                async with app.run_test(size=(110, 35)) as pilot:
                    app._received("Account alice@example.com")
                    app._received("Device emulator-5554")
                    app.action_toggle_debug()
                    await pilot.pause()
                    self.assertEqual(len(app.query_one("#debug_log", RichLog).lines), 2)
                    app._start(1, False)
                    await pilot.pause()
                    self.assertFalse(app._last_output)
                    self.assertFalse(app._run_output)
                    self.assertEqual(len(app.query_one("#debug_log", RichLog).lines), 0)
                    self.assertIn("Checking…", str(app.query_one("#account", Static).render()))
                    self.assertNotIn("al***", str(app.query_one("#account", Static).render()))
                    self.assertIn("Auto-detect", str(app.query_one("#device", Static).render()))
                    self.assertFalse(app.query_one("#manual", Button).display)

    async def test_step_one_keeps_masked_account_hint_and_drops_it_on_device_change(self):
        from device_diagnostics import ConnectionStatus
        from textual.widgets import Button, Static
        from tui import GoogleAITUI
        from tui_core import mask_email

        for device_changed in (False, True):
            with self.subTest(device_changed=device_changed), tempfile.TemporaryDirectory() as directory:
                app = GoogleAITUI(repo=Path(directory))
                # Keep the synthetic connection and mocked worker active for
                # the entire session, including queued events during teardown.
                with patch.object(app, "_poll_connection"), patch.object(app, "run_stage") as run:
                    async with app.run_test(size=(110, 35)) as pilot:
                        await pilot.pause()
                        serial = "emulator-5554"
                        account = "fixture@example.com"
                        app._connection_state = ConnectionStatus("connected", (serial,))
                        app._display_account_candidates([account], serial)
                        button = app.query_one("#quickstart", Button)
                        self.assertTrue(button.visible)
                        self.assertFalse(button.disabled)
                        button.press()
                        # Button.Pressed is asynchronous on slower Windows runners.
                        for _ in range(100):
                            await pilot.pause()
                            if run.called:
                                break
                            await asyncio.sleep(0.05)
                        run.assert_called_once_with(1)
                        card = app.query_one("#account", Static)
                        self.assertIn(mask_email(account), str(card.render()))
                        self.assertIn("Checking", str(card.render()))
                        self.assertNotIn(account, str(card.render()))
                        self.assertIsNone(app._verified_account)
                        app._received("Device " + ("emulator-5556" if device_changed else serial))
                        app._finished(1, Outcome("listed", "Offers listed", "Review offers."), {"offers": []})
                        self.assertEqual(mask_email(account) in str(card.render()), not device_changed)
                        self.assertIn("Play unverified", str(card.render()))
                        self.assertFalse(app._offer_check_ready)

    async def test_debug_reopen_includes_hidden_lines_without_duplicates(self):
        from textual.widgets import RichLog
        from tui import GoogleAITUI

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            async with app.run_test(size=(110, 35)) as pilot:
                app._received("ADB first line")
                app.action_toggle_debug()
                await pilot.pause()
                self.assertEqual(len(app.query_one("#debug_log", RichLog).lines), 1)
                app.action_toggle_debug()  # Hide technical details
                app._received("ADB second line")
                app.action_toggle_debug()  # Reopen with the full current-run buffer
                await pilot.pause()
                self.assertEqual(len(app.query_one("#debug_log", RichLog).lines), 2)

    async def test_verified_account_captured_only_from_structured_status(self):
        from tui import GoogleAITUI

        with tempfile.TemporaryDirectory() as directory:
            with patch("tui.sys.platform", "win32"):
                app = GoogleAITUI(repo=Path(directory))
            with patch.object(GoogleAITUI, "run_stage"):
                async with app.run_test(size=(110, 35)):
                    app._received("Message about Account other@example.com")
                    self.assertIsNone(app._verified_account)
                    app._received("  Account      Alice@Example.com")
                    self.assertEqual(app._verified_account, "alice@example.com")
                    from device_diagnostics import ConnectionStatus
                    app._offer_check_ready = True
                    app._offer_ready_device = "emulator-5554"
                    app._offer_ready_account = "alice@example.com"
                    app._connection_state = ConnectionStatus("connected", ("emulator-5554",))
                    app._start(3, True)
                    self.assertIsNone(app._verified_account)

    async def test_busy_state_locks_run_and_reload_but_keeps_debug_available(self):
        from textual.widgets import Button, Select
        from tui import GoogleAITUI
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            with patch.object(GoogleAITUI, "run_stage"):
                async with app.run_test(size=(110, 35)) as pilot:
                    app._start(1, False)
                    self.assertTrue(app.query_one("#run", Button).disabled)
                    self.assertTrue(app.query_one("#step", Select).disabled)
                    self.assertTrue(app.query_one("#quickstart", Button).disabled)
                    self.assertTrue(app.query_one("#reload", Button).disabled)
                    self.assertFalse(app.query_one("#debug", Button).disabled)
                    self.assertTrue(app.query_one("#stop", Button).display)

    async def test_stop_is_real_only_for_read_only_checks(self):
        from tui import GoogleAITUI
        from textual.widgets import Button
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            with patch.object(GoogleAITUI, "terminate_readonly_child") as stop:
                async with app.run_test(size=(110, 35)):
                    app.busy = True
                    app.current_step = 1
                    app.stop_pressed()
                    self.assertTrue(app._cancel_requested)
                    stop.assert_called_once()
                    app._cancel_requested = False
                    app.current_step = 3
                    app.stop_pressed()
                    self.assertTrue(app._stop_after_step)
                    self.assertFalse(app._cancel_requested)
                    button = app.query_one("#stop", Button)
                    self.assertTrue(button.disabled)
                    self.assertIn("Stop queued", str(button.label))

    async def test_quit_during_checkout_queues_exit_without_killing_process(self):
        from tui import GoogleAITUI
        from textual.widgets import Button
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            with patch.object(GoogleAITUI, "terminate_readonly_child") as stop:
                async with app.run_test(size=(110, 35)):
                    app.busy = True
                    app.current_step = 3
                    app.action_quit_safely()
                    self.assertTrue(app._exit_after_step)
                    self.assertTrue(app._stop_after_step)
                    self.assertFalse(app._cancel_requested)
                    self.assertTrue(app.query_one("#exit", Button).disabled)
                    self.assertIn("Exit queued", str(app.query_one("#stop", Button).label))
                    stop.assert_not_called()

    async def test_checkout_review_marker_keeps_stage_busy(self):
        from tui import GoogleAITUI
        from textual.widgets import Button, Static
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            async with app.run_test(size=(110, 35)):
                app.busy = True
                app.current_step = 3
                app._received("EPLUS_CHECKOUT_REVIEW:unconfirmed")
                self.assertIn("could not confirm", str(app.query_one("#activity", Static).render()))
                self.assertTrue(app.busy)
                self.assertTrue(app.query_one("#next", Button).disabled)

    async def test_startup_probe_displays_masked_account_without_approval(self):
        from device_diagnostics import ConnectionStatus
        from tui import GoogleAITUI
        from textual.widgets import Static
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory), startup_probe=True)
            with patch.object(app, "discover_account_candidates") as discover:
                async with app.run_test(size=(110, 35)) as pilot:
                    await pilot.pause()
                    app._poll_connection.assert_called_once_with(startup=True)
                    device = ConnectionStatus("connected", ("fixture-device",))
                    app._connection_polled(device, app._connection_generation, True)
                    discover.assert_called_once_with("fixture-device", app._connection_generation)
                    app._show_detected_accounts("fixture-device", app._connection_generation,
                                                ["fixture@example.test"])
                    self.assertIn("ADB", str(app.query_one("#device", Static).render()))
                    label = str(app.query_one("#account", Static).render())
                    self.assertIn("Play unverified", label)
                    self.assertNotIn("fixture@example.test", label)
                    self.assertFalse(app._offer_check_ready)

    async def test_startup_account_probe_skips_ambiguous_transports(self):
        from device_diagnostics import ConnectionStatus
        from tui import GoogleAITUI
        from textual.widgets import Static
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory), startup_probe=True)
            with patch.object(app, "discover_account_candidates") as discover, patch.object(app, "_poll_connection"):
                async with app.run_test(size=(110, 35)):
                    app._connection_polled(ConnectionStatus("connected", ("fixture-a", "fixture-b")),
                                           app._connection_generation, True)
                    discover.assert_not_called()
                    self.assertIn("device not resolved", str(app.query_one("#account", Static).render()))
                    self.assertFalse(app._offer_check_ready)

    async def test_reconnect_invalidates_old_account_result(self):
        from device_diagnostics import ConnectionStatus
        from tui import GoogleAITUI
        from textual.widgets import Static
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory), startup_probe=True)
            with patch.object(app, "discover_account_candidates"), patch.object(app, "_poll_connection"):
                async with app.run_test(size=(110, 35)):
                    connected = ConnectionStatus("connected", ("fixture-device",))
                    app._connection_polled(connected, app._connection_generation, True)
                    old = app._connection_generation
                    app._connection_polled(ConnectionStatus("disconnected"), old, True)
                    app._connection_polled(connected, app._connection_generation, True)
                    app._show_detected_accounts("fixture-device", old, ["old@example.test"])
                    label = str(app.query_one("#account", Static).render())
                    self.assertNotIn("Play unverified", label)
                    app._show_detected_accounts("fixture-device", app._connection_generation, ["new@example.test"])
                    self.assertIn("Play unverified", str(app.query_one("#account", Static).render()))

    async def test_automatic_account_failure_differs_from_empty_result(self):
        from device_diagnostics import ConnectionStatus
        from tui import GoogleAITUI
        from textual.widgets import Static
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            async with app.run_test(size=(110, 35)):
                app._connection_state = ConnectionStatus("connected", ("fixture-device",))
                app._show_detected_accounts("fixture-device", app._connection_generation, None)
                self.assertIn("Lookup unavailable", str(app.query_one("#account", Static).render()))
                app._show_detected_accounts("fixture-device", app._connection_generation, [])
                self.assertIn("No Android account detected", str(app.query_one("#account", Static).render()))

    async def test_late_manual_account_lookup_does_not_interrupt_offer_check(self):
        from tui import GoogleAITUI
        from textual.widgets import Button, Static
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            async with app.run_test(size=(110, 35)):
                app.busy = True
                app._accounts_loading = True
                original = app.screen
                status = str(app.query_one("#state", Static).render())
                app._account_candidates_loaded(["fixture@example.invalid"], "fixture-device")
                self.assertFalse(app._accounts_loading)
                self.assertTrue(app.query_one("#choose_account", Button).disabled)
                self.assertIs(app.screen, original)
                self.assertEqual(str(app.query_one("#state", Static).render()), status)

    async def test_account_picker_updates_card_before_selection(self):
        from tui import AccountPicker, GoogleAITUI
        from textual.widgets import Static
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            async with app.run_test(size=(110, 35)) as pilot:
                app._account_candidates_loaded(["fixture@example.test"], "fixture-device")
                await pilot.pause()
                self.assertIsInstance(app.screen, AccountPicker)
                label = str(app.screen_stack[0].query_one("#account", Static).render())
                self.assertIn("Play unverified", label)
                self.assertNotIn("fixture@example.test", label)
                app.screen.dismiss(None)
                await pilot.pause()
                self.assertIsNone(app._selected_account)
                self.assertFalse(app._offer_check_ready)

    async def test_quit_during_readonly_requests_stop(self):
        from tui import GoogleAITUI
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            with patch.object(GoogleAITUI, "terminate_readonly_child") as stop:
                async with app.run_test(size=(110, 35)):
                    app.busy = True
                    app.current_step = 0
                    app.action_quit_safely()
                    self.assertTrue(app._exit_after_step)
                    self.assertTrue(app._cancel_requested)
                    stop.assert_called_once()

    async def _click_ultra_run(self, pilot, *, open_tab=True):
        from textual.widgets import Button

        app = pilot.app
        if open_tab:
            self.assertTrue(await pilot.click("#tab_ultra"))
            await pilot.pause()
            if not app.advanced_visible:
                app.advanced_pressed()
            await pilot.pause()
        run = app.query_one("#run", Button)
        # Wait for the layout refresh before clicking the button once.
        for _ in range(50):
            await pilot.pause(0.1)
            region = run.region
            if not region.area or not app.screen.region.contains_region(region):
                continue
            offset = (region.width // 2, region.height // 2)
            target, _ = app.get_widget_at(region.x + offset[0], region.y + offset[1])
            if target is run and not run.disabled:
                self.assertTrue(await pilot.click(run, offset=offset))
                return run
        self.fail("Run this step is not clickable after opening the Ultra tab")

    async def test_windows_home_opens_step_two_review_without_offer_browsing(self):
        from textual.widgets import Button, Static
        from tui import Approval, GoogleAITUI

        for size in ((90, 20), (110, 35)):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as directory:
                app = GoogleAITUI(repo=Path(directory))
                app.windows_mode = True
                lookup_started = asyncio.Event()
                with patch.object(app, "_poll_connection"), \
                        patch.object(app, "_read_checkout_profile",
                                     side_effect=lambda *_: lookup_started.set()) as lookup, \
                        patch.object(app, "_start") as start:
                    async with app.run_test(size=size) as pilot:
                        await pilot.pause()
                        self.assertTrue(app.query_one("#quickstart", Button).display)
                        self.assertFalse(app._offer_check_ready)
                        self.assertFalse(app.advanced_visible)
                        start.assert_not_called()
                        lookup.assert_not_called()
                        run = await self._click_ultra_run(pilot)
                        await asyncio.wait_for(lookup_started.wait(), timeout=5)
                        lookup.assert_called_once_with(2, False, False)
                        self.assertTrue(run.disabled)
                        start.assert_not_called()
                        app._checkout_profile_ready(2, False, False, {
                            "status": "ready", "account": "test@example.invalid", "serial": "emulator-5554",
                        })
                        await pilot.pause()
                        self.assertIsInstance(app.screen, Approval)
                        message = app.screen.query_one("#approval_message", Static).render().plain
                        self.assertIn("charge your payment method", message)
                        start.assert_not_called()
                        if size[0] == 90:
                            await pilot.click("#cancel")
                            start.assert_not_called()
                        else:
                            await pilot.click("#approve")
                            start.assert_called_once_with(2, False, active_profile=(
                                "test@example.invalid", "emulator-5554",
                            ))
                        self.assertNotIsInstance(app.screen, Approval)

    async def test_step_two_reports_unresponsive_android_instead_of_account_failure(self):
        from tui import GoogleAITUI, SetupNotice

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            app.windows_mode = True
            lookup_started = asyncio.Event()
            with patch.object(app, "_poll_connection"), \
                    patch.object(app, "_read_checkout_profile",
                                 side_effect=lambda *_: lookup_started.set()) as lookup, \
                    patch.object(app, "_start") as start:
                async with app.run_test(size=(90, 20)) as pilot:
                    await pilot.pause()
                    run = await self._click_ultra_run(pilot)
                    await asyncio.wait_for(lookup_started.wait(), timeout=5)
                    lookup.assert_called_once_with(2, False, False)
                    self.assertTrue(run.disabled)
                    app._checkout_profile_ready(2, False, False, {"status": "adb_shell_unresponsive"})
                    await pilot.pause()
                    self.assertIsInstance(app.screen, SetupNotice)
                    self.assertIn("Restart the Android instance", app.screen.instruction)
                    start.assert_not_called()
                    self.assertTrue(await pilot.click("#notice_close"))
                    self.assertFalse(run.disabled)

    async def test_step_three_explains_missing_step_two_result_in_a_dialog(self):
        from tui import GoogleAITUI, SetupNotice

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            with patch.object(app, "_poll_connection"):
                async with app.run_test(size=(90, 20)) as pilot:
                    next_button = app.query_one("#next")
                    result = cli_issue_outcome(["EPLUS_ISSUE:plan_a_initial_required"], 3)
                    app._finished(3, result, None)
                    await pilot.pause()
                    self.assertIsInstance(app.screen, SetupNotice)
                    self.assertIn("30 GB + Gmail Add-on", app.screen.notice_title)
                    self.assertIn("If it is already active or pending, do not buy it again", app.screen.instruction)
                    self.assertFalse(next_button.display)

    async def test_quick_check_starts_readonly_step_without_approval(self):
        from textual.widgets import Button
        from tui import GoogleAITUI
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            with patch.object(GoogleAITUI, "_confirm_stage") as confirm:
                async with app.run_test(size=(110, 35)) as pilot:
                    await pilot.click("#quickstart")
                    await pilot.pause()
                    confirm.assert_called_once_with(1, False)
                    self.assertFalse(app.query_one("#workflow_actions").display)
                    self.assertTrue(app.query_one("#status_panel").display)

    async def test_ultra_scan_can_be_stopped_without_opening_checkout(self):
        import threading
        import tui
        from tui import GoogleAITUI

        children = []

        class BlockingChild:
            def __init__(self, command, **kwargs):
                self.command, self.kwargs, self.pid, self.returncode = command, kwargs, 4242, None
                self.released = threading.Event()
                children.append(self)

            def poll(self):
                return self.returncode

            def communicate(self, timeout=None):
                self.released.wait(10)
                return ("", "")

        def kill(child):
            child.returncode = 1
            child.released.set()

        profile = json.dumps({"status": "ready", "serial": "emulator-5554", "account": "tester@example.com"})
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            with patch.object(GoogleAITUI, "_account_runtime_value", return_value=profile), \
                 patch.object(tui.subprocess, "Popen", BlockingChild), \
                 patch.object(GoogleAITUI, "_kill_process_tree", side_effect=kill) as killer, \
                 patch.object(GoogleAITUI, "push_screen") as push:
                async with app.run_test(size=(90, 20)) as pilot:
                    await pilot.click("#tab_ultra")
                    app.ultra_checkout_pressed()
                    for _ in range(50):
                        if children:
                            break
                        await pilot.pause(0.05)
                    self.assertEqual(len(children), 1)
                    self.assertIn("--scan", children[0].command)
                    self.assertNotIn("--approve", children[0].command)
                    stop = app.query_one("#ultra_scan_stop")
                    self.assertTrue(stop.display)
                    self.assertFalse(stop.disabled)
                    self.assertEqual(str(stop.label), "Stop scan")
                    self.assertEqual(stop.region.y, app.query_one("#ultra_product").region.y)
                    self.assertFalse(app.query_one("#ultra_checkout").display)
                    self.assertFalse(app.query_one("#stop").display)
                    self.assertTrue(app.query_one("#ultra_checkout").disabled)
                    await pilot.click("#tab_settings")
                    self.assertTrue(app.query_one("#stop").display)
                    await pilot.click("#tab_ultra")
                    self.assertFalse(app.query_one("#stop").display)
                    self.assertTrue(app.query_one("#ultra_scan_stop").display)
                    self.assertFalse(app.query_one("#ultra_scan_stop").disabled)
                    self.assertFalse(app.query_one("#ultra_checkout").display)
                    await pilot.click("#ultra_scan_stop")
                    for _ in range(50):
                        if not app.busy:
                            break
                        await pilot.pause(0.05)
                    self.assertFalse(app.busy)
                    killer.assert_called_once_with(children[0])
                    self.assertIn("Scan stopped", str(app.query_one("#state").render()))
                    self.assertIn("Ultra · Ready", str(app.query_one("#stage_ultra_direct").render()))
                    self.assertFalse(app.query_one("#stop").display)
                    self.assertFalse(app.query_one("#ultra_scan_stop").display)
                    self.assertTrue(app.query_one("#ultra_checkout").display)
                    self.assertFalse(app.query_one("#ultra_checkout").disabled)
                    push.assert_not_called()
                    self.assertEqual(len(children), 1)

    async def test_ultra_checkout_opening_has_no_stop(self):
        import threading
        import tui
        from tui import GoogleAITUI
        from ultra_checkout import ULTRA

        children = []

        class BlockingChild:
            def __init__(self, command, **kwargs):
                self.command, self.kwargs, self.pid, self.returncode = command, kwargs, 4243, None
                self.released = threading.Event()
                children.append(self)

            def poll(self):
                return self.returncode

            def communicate(self, timeout=None):
                self.released.wait(10)
                self.returncode = 0
                return ("", "")

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            with patch.object(tui.subprocess, "Popen", BlockingChild), \
                 patch.object(GoogleAITUI, "_kill_process_tree") as killer:
                async with app.run_test(size=(90, 20)) as pilot:
                    await pilot.click("#tab_ultra")
                    step, locks = app._lock_pro_controls("Open Ultra checkout", "test", ultra=True)
                    app.run_ultra_checkout("emulator-5554", "tester@example.com", "0" * 64, step, locks, ULTRA)
                    for _ in range(50):
                        if children:
                            break
                        await pilot.pause(0.05)
                    self.assertIn("--approve", children[0].command)
                    self.assertNotIn("creationflags", children[0].kwargs)
                    self.assertNotIn("start_new_session", children[0].kwargs)
                    self.assertFalse(app.query_one("#stop").display)
                    self.assertFalse(app.query_one("#ultra_scan_stop").display)
                    self.assertEqual(str(app.query_one("#ultra_checkout").label), "Opening...")
                    app.stop_pressed()
                    app.action_quit_safely()
                    killer.assert_not_called()
                    self.assertTrue(app.busy)
                    with patch.object(app, "exit") as exit_app:
                        children[0].released.set()
                        for _ in range(50):
                            if not app.busy:
                                break
                            await pilot.pause(0.05)
                        exit_app.assert_called_once()
                    killer.assert_not_called()

    async def test_ultra_profile_failure_shows_actionable_notice_and_logs_debug(self):
        from tui import GoogleAITUI, SetupNotice

        cases = (
            (json.dumps({"status": "adb_missing"}), "ADB is unavailable"),
            (json.dumps({"status": "device_missing"}), "Android is not connected"),
            (json.dumps({"status": "ready", "serial": "emulator-5554", "account": "other@example.com"}),
             "Google Play is using a different account"),
        )
        for profile_payload, expected_title in cases:
            with self.subTest(expected_title=expected_title), tempfile.TemporaryDirectory() as directory:
                app = GoogleAITUI(repo=Path(directory))
                app._selected_account = "selected@example.com"
                with patch.object(GoogleAITUI, "_account_runtime_value", return_value=profile_payload), \
                     patch("tui.run_child") as child:
                    async with app.run_test(size=(90, 20)) as pilot:
                        await pilot.click("#tab_ultra")
                        app.ultra_checkout_pressed()
                        await app.workers.wait_for_complete()
                        await pilot.pause()
                        self.assertFalse(app.busy)
                        self.assertIsInstance(app.screen, SetupNotice)
                        self.assertEqual(app.screen.notice_title, expected_title)
                        child.assert_not_called()

    async def test_ultra_scan_error_surfaces_issue_and_redacts_debug_log(self):
        import tui
        from tui import GoogleAITUI, SetupNotice

        profile = json.dumps({"status": "ready", "serial": "emulator-5554", "account": "tester@example.com"})
        failed = subprocess.CompletedProcess(
            ["ultra_checkout.py"], 1,
            stdout="EPLUS_ISSUE:app_not_started\n[X] Google One did not start for tester@example.com on emulator-5554.\n",
            stderr="",
        )
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            with patch.object(GoogleAITUI, "_account_runtime_value", return_value=profile), \
                 patch.object(tui, "run_child", return_value=failed):
                async with app.run_test(size=(90, 20)) as pilot:
                    await pilot.click("#tab_ultra")
                    app.ultra_checkout_pressed()
                    await app.workers.wait_for_complete()
                    await pilot.pause()
                    self.assertFalse(app.busy)
                    self.assertIsInstance(app.screen, SetupNotice)
                    self.assertEqual(app.screen.notice_title, "Google One could not be opened")
                    logged = "\n".join(app._last_output)
                    self.assertNotIn("tester@example.com", logged)
                    self.assertNotIn("emulator-5554", logged)
                    self.assertNotIn("EPLUS_ISSUE:", logged)

    async def test_ultra_product_dropdown_switches_to_20tb_plan(self):
        from textual.widgets import Select
        from tui import GoogleAITUI

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            with patch.object(app, "run_ultra_checkout") as runner:
                async with app.run_test(size=(110, 35)) as pilot:
                    await pilot.click("#tab_ultra")
                    picker = app.query_one("#ultra_product", Select)
                    from sku_catalog import CATALOG
                    products = CATALOG.ultra_monthly_products
                    self.assertEqual(picker.value, products["30 TB"])
                    self.assertEqual(picker._options, [
                        (f"Ultra {label} · {sku}", sku) for label, sku in products.items()
                    ])
                    picker.value = products["20 TB"]
                    await pilot.pause()
                    await pilot.click("#ultra_checkout")
                    runner.assert_called_once()
                    self.assertEqual(runner.call_args.args[5], products["20 TB"])
                    self.assertTrue(picker.disabled)

    async def test_advanced_controls_are_explicitly_opt_in(self):
        from textual.widgets import Button
        from tui import GoogleAITUI
        for size in ((110, 35), (90, 20)):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as directory:
                app = GoogleAITUI(repo=Path(directory))
                async with app.run_test(size=size) as pilot:
                    self.assertFalse(app.query_one("#workflow_actions").display)
                    await pilot.click("#tab_ultra")
                    await pilot.pause()
                    toggle = app.query_one("#advanced_toggle", Button)
                    self.assertEqual(toggle.content_region.height, 1)
                    self.assertGreaterEqual(toggle.content_region.width, len("Legacy steps  +"))
                    self.assertFalse(app.query_one("#workflow_actions").display)
                    self.assertTrue(app.query_one("#ultra_direct_row").display)
                    self.assertEqual(str(app.query_one("#ultra_checkout").label), "Run this step")
                    self.assertEqual(str(app.query_one("#ultra_checkout").label), str(app.query_one("#stack_pro_step").label))
                    self.assertIn("Ultra · Ready", str(app.query_one("#stage_ultra_direct").render()))
                    self.assertTrue(await pilot.click("#advanced_toggle"))
                    await pilot.pause()
                    self.assertEqual(toggle.content_region.height, 1)
                    self.assertGreaterEqual(toggle.content_region.width, len("Hide legacy steps  −"))
                    self.assertTrue(app.query_one("#workflow_actions").display)
                    self.assertFalse(app.query_one("#ultra_direct_row").display)
                    app.advanced_pressed()
                    self.assertFalse(app.query_one("#workflow_actions").display)

    async def test_welcome_keeps_checkout_notice_out_of_the_read_only_view(self):
        from tui import GoogleAITUI

        for size in ((110, 35), (90, 20)):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as directory:
                app = GoogleAITUI(repo=Path(directory))
                with patch("tui.subprocess.Popen") as launch:
                    async with app.run_test(size=size) as pilot:
                        await pilot.pause()
                        self.assertFalse(app.query("#payment_notice, #payment_notice_compact"))
                        self.assertGreater(app.query_one("#status_panel").region.height, 3)
                        self.assertTrue(app.query_one("#quickstart").display)
                    launch.assert_not_called()

    async def test_connection_popup_aligns_actions_and_stacks_them_when_narrow(self):
        from textual.app import App
        from textual.widgets import Button
        from tui import ConnectionNotice

        for platform in ("win32", "linux"):
            with self.subTest(platform=platform):
                app = App()
                async with app.run_test(size=(110, 35)) as pilot:
                    notice = ConnectionNotice(
                        "Android is not connected",
                        "Start MuMu, enable ADB debugging and approve any Android authorization prompt. "
                        "The connection will be checked again automatically.",
                    )
                    with patch("tui.sys.platform", platform):
                        await app.push_screen(notice)
                    await pilot.pause()
                    buttons = list(notice.query(Button))
                    expected = ["connection_retry", "notice_close"]
                    if platform == "win32":
                        expected.insert(0, "connection_start_mumu")
                    self.assertEqual([button.id for button in buttons], expected)

                    for width, height in ((110, 35), (90, 20), (44, 18), (68, 20), (44, 18)):
                        with self.subTest(size=(width, height)):
                            await pilot.resize_terminal(width, height)
                            await pilot.pause()
                            regions = [button.region for button in buttons]
                            widths = [region.width for region in regions]
                            self.assertLessEqual(max(widths) - min(widths), 1)
                            actions = notice.query_one("#connection_actions").region
                            card = notice.query_one("#notice_card").content_region
                            self.assertTrue(card.contains_region(actions))
                            self.assertTrue(all(actions.contains_region(region) for region in regions))
                            if width == 44:
                                self.assertTrue(all(region.x == actions.x for region in regions))
                                for above, below in zip(regions, regions[1:]):
                                    self.assertEqual(below.y - above.bottom, 1)
                            else:
                                self.assertTrue(all(region.y == actions.y for region in regions))
                                self.assertEqual(regions[0].x, actions.x)
                                self.assertEqual(regions[-1].right, actions.right)
                                for left, right in zip(regions, regions[1:]):
                                    self.assertEqual(right.x - left.right, 1)
                            for button in buttons:
                                label_width = len(str(button.label)) + 2 * button.styles.line_pad
                                self.assertGreaterEqual(button.content_region.width, label_width)

                    buttons[0].focus()
                    for button in buttons[1:]:
                        await pilot.press("tab")
                        self.assertIs(notice.focused, button)
                    await pilot.press("enter")
                    self.assertIsNot(app.screen, notice)

    async def test_start_mumu_popup_restores_controls_on_failure(self):
        from tui import ConnectionNotice, GoogleAITUI
        from textual.widgets import Button, Static
        from mumu_remote import MuMuError
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            async with app.run_test(size=(110, 35)) as pilot:
                notice = ConnectionNotice("Disconnected", "Retry the connection.")
                with patch("tui.sys.platform", "win32"):
                    app.push_screen(notice)
                    await pilot.pause()
                with patch("device_diagnostics.locate_adb", return_value="adb"), \
                     patch("mumu_remote.connect_existing_instance", side_effect=MuMuError("Choose an existing instance.")):
                    notice.start_mumu()
                    for control in ("#connection_start_mumu", "#connection_retry", "#notice_close"):
                        self.assertTrue(notice.query_one(control, Button).disabled)
                    for _ in range(50):
                        await pilot.pause(0.02)
                        if notice._retry_started is None:
                            break
                self.assertIsNone(notice._retry_started)
                for control in ("#connection_start_mumu", "#connection_retry", "#notice_close"):
                    self.assertFalse(notice.query_one(control, Button).disabled)
                self.assertIn("Choose an existing instance.", str(notice.query_one("#connection_instruction", Static).render()))
                self.assertFalse(app._offer_check_ready)

    async def test_connection_popup_retry_shows_timer_and_recovers(self):
        from tui import ConnectionNotice, GoogleAITUI
        from device_diagnostics import ConnectionStatus
        from textual.widgets import Button

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            async with app.run_test(size=(90, 20)) as pilot:
                notice = ConnectionNotice("Disconnected", "Retry the connection.")
                app.push_screen(notice)
                await pilot.pause()
                with patch.object(notice, "_retry_connection_worker") as worker:
                    retry = notice.query_one("#connection_retry", Button)
                    close = notice.query_one("#notice_close", Button)
                    self.assertEqual(retry.region.y, close.region.y)
                    self.assertLessEqual(abs(retry.region.width - close.region.width), 1)
                    notice.retry_connection()
                    self.assertTrue(notice.query_one("#connection_retry", Button).disabled)
                    self.assertEqual(str(notice.query_one("#connection_retry", Button).label), "Retrying… 0s")
                    notice.retry_connection()
                    worker.assert_called_once()
                notice._retry_finished(ConnectionStatus("disconnected"))
                self.assertFalse(notice.query_one("#connection_retry", Button).disabled)
                notice._retry_finished(ConnectionStatus("connected", ("emulator-5554",)))
                await pilot.pause()
                self.assertNotIsInstance(app.screen, ConnectionNotice)

    async def test_native_paid_selection_does_not_require_offer_browsing(self):
        from tui import GoogleAITUI
        from textual.widgets import Button, Select

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            app.windows_mode = False
            async with app.run_test(size=(90, 20)) as pilot:
                app.query_one("#step", Select).value = 2
                app._update_run_mode()
                self.assertFalse(app.query_one("#refresh_offers", Button).display)
                self.assertFalse(app.query_one("#run", Button).disabled)
                with patch.object(app, "_confirm_stage") as confirm:
                    app.refresh_offers_pressed()
                confirm.assert_called_once_with(1, False)
                app._offer_check_ready = True
                app._update_run_mode()
                self.assertFalse(app.query_one("#refresh_offers", Button).display)

    async def test_reload_restarts_idle_dashboard_and_is_blocked_during_stage(self):
        from tui import GoogleAITUI
        from textual.widgets import Button
        import sys

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            async with app.run_test(size=(90, 20)):
                with patch("tui.os.execv") as restart:
                    app.reload_pressed()
                    restart.assert_called_once_with(
                        sys.executable, [sys.executable, str(app.repo / "tui.py")])
                    restart.reset_mock()
                    with patch.object(app, "run_stage"):
                        app._start(1, False)
                    self.assertTrue(app.query_one("#reload", Button).disabled)
                    app.reload_pressed()
                    restart.assert_not_called()

    async def test_environment_tick_requires_completion_marker_in_current_run(self):
        from tui import GoogleAITUI
        from textual.widgets import Static

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            async with app.run_test(size=(90, 20)):
                app._received("EPLUS_STAGE_DONE:0")
                self.assertNotIn("✓", app.query_one("#stage_0", Static).render().plain)
                with patch.object(app, "run_stage"):
                    app._start(1, False)
                app._received("Device emulator-5554")
                self.assertNotIn("✓", app.query_one("#stage_0", Static).render().plain)
                app._received("EPLUS_STAGE_DONE:0")
                self.assertIn("✓", app.query_one("#stage_0", Static).render().plain)
                self.assertIn("●", app.query_one("#stage_1", Static).render().plain)

    async def test_startup_restores_attempted_steps_without_unlocking_checkout(self):
        from tui import GoogleAITUI
        from stage_history import record_history
        from textual.widgets import Static

        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            record_history(repo, "selected@example.com", 2, "checkout_requested")
            app = GoogleAITUI(repo=repo)
            async with app.run_test(size=(90, 20)):
                self.assertIn("↺", app.query_one("#stage_2", Static).render().plain)
                self.assertIn("Step 2", app.query_one("#history", Static).render().plain)
                self.assertFalse(app._offer_check_ready)
                self.assertIsNone(app._verified_account)

    async def test_account_history_survives_restart_without_unlocking_paid_steps(self):
        from tui import GoogleAITUI
        from stage_history import record_history
        from textual.widgets import Static

        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            record_history(repo, "selected@example.com", 2, "checkout_requested")
            app = GoogleAITUI(repo=repo)
            async with app.run_test(size=(90, 20)):
                app._account_chosen("selected@example.com")
                history = app.query_one("#history", Static).render().plain
                self.assertIn("Step 2", history)
                self.assertIn("verify in Google Play", history)
                self.assertFalse(app._offer_check_ready)
                app._account_chosen("other@example.com")
                self.assertNotIn("Step 2", app.query_one("#history", Static).render().plain)

    async def test_paid_stage_button_shows_running_step_and_elapsed_seconds(self):
        from tui import GoogleAITUI
        from textual.widgets import Button
        from tui_core import Outcome

        for step in range(2, 5):
            with self.subTest(step=step), tempfile.TemporaryDirectory() as directory:
                app = GoogleAITUI(repo=Path(directory))
                async with app.run_test(size=(90, 20)):
                    with patch.object(app, "run_stage") as run:
                        from device_diagnostics import ConnectionStatus
                        app._offer_check_ready = True
                        app._offer_ready_device = "emulator-5554"
                        app._offer_ready_account = "selected@example.test"
                        app._connection_state = ConnectionStatus("connected", ("emulator-5554",))
                        app._start(step, False)
                        button = app.query_one("#quickstart", Button)
                        self.assertTrue(button.disabled)
                        self.assertTrue(button.display)
                        self.assertTrue(button.has_class("checking"))
                        self.assertEqual(str(button.label), f"Running Ultra Step {step - 1}… 0s")
                        run_button = app.query_one("#run", Button)
                        self.assertEqual(str(run_button.label), f"Running Ultra Step {step - 1}… 0s")
                        self.assertTrue(run_button.has_class("checking"))
                        with patch("tui.time.monotonic", return_value=app._started_at + 92.5):
                            app._refresh_elapsed()
                        self.assertEqual(str(button.label), f"Running Ultra Step {step - 1}… 92s")
                        self.assertEqual(str(run_button.label), f"Running Ultra Step {step - 1}… 92s")
                        app.quickstart_pressed()
                        run.assert_called_once_with(step)
                    app._finished(step, Outcome("cancelled", "Stopped", ""), None)
                    self.assertFalse(button.has_class("checking"))
                    self.assertNotIn("Running Step", str(button.label))
                    self.assertFalse(run_button.has_class("checking"))
                    self.assertNotIn("Running Step", str(run_button.label))

    async def test_account_choice_is_next_to_account_and_locked_during_stage(self):
        from tui import GoogleAITUI
        from textual.widgets import Button

        for size in ((90, 20), (110, 35)):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as directory:
                app = GoogleAITUI(repo=Path(directory))
                async with app.run_test(size=size) as pilot:
                    await pilot.pause()
                    button = app.query_one("#choose_account", Button)
                    account = app.query_one("#account")
                    self.assertEqual(button.region.y, account.region.y)
                    self.assertGreaterEqual(button.region.x, account.region.right)
                    self.assertLessEqual(button.region.right, size[0])
                    with patch.object(app, "run_stage"):
                        app._start(1, False)
                    self.assertTrue(button.disabled)

    async def test_live_status_uses_remaining_height_after_actions(self):
        from tui import GoogleAITUI

        for size in ((90, 20), (110, 35), (150, 45)):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as directory:
                app = GoogleAITUI(repo=Path(directory))
                async with app.run_test(size=size) as pilot:
                    await pilot.pause()
                    welcome = app.query_one("#welcome_panel")
                    status = app.query_one("#status_panel")
                    self.assertLessEqual(welcome.region.height, 11)
                    self.assertGreaterEqual(status.region.height, 5)
                    if size[1] >= 35:
                        self.assertGreater(status.region.height, welcome.region.height)
                    await pilot.click("#tab_ultra")
                    self.assertGreaterEqual(status.region.height, 5)
                    self.assertFalse(app.query_one("#workflow_actions").display)
                    self.assertTrue(app.query_one("#ultra_direct_row").display)

    async def test_live_status_shows_latest_activity_above_other_details(self):
        from textual.widgets import Static
        from tui import GoogleAITUI

        for size in ((90, 20), (110, 35)):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as directory:
                app = GoogleAITUI(repo=Path(directory))
                async with app.run_test(size=size) as pilot:
                    app._received("Preparing Frida")
                    app._received("Querying offers")
                    await pilot.pause()
                    activity = app.query_one("#activity", Static)
                    self.assertEqual(activity.render().plain, "Checking available offers...")
                    self.assertLess(activity.region.y, app.query_one("#state").region.y)
                    self.assertFalse(app.query_one("#live_step").display)
                    self.assertLess(activity.region.y, app.query_one("#status_panel").content_region.bottom)

    async def test_technical_log_reveals_and_follows_latest_output(self):
        from textual.widgets import RichLog
        from tui import GoogleAITUI

        for size in ((90, 20), (110, 35)):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as directory:
                app = GoogleAITUI(repo=Path(directory))
                async with app.run_test(size=size) as pilot:
                    for number in range(40):
                        app._received(f"Log line {number}")
                    app.action_toggle_debug()
                    await pilot.pause(0.2)
                    log = app.query_one("#debug_log", RichLog)
                    results = app.query_one("#results")
                    # A busy runner may need a few refresh cycles to measure the
                    # newly visible RichLog. Keep a bounded real scroll assertion.
                    for _ in range(12):
                        if log.max_scroll_y > 0 and log.scroll_y == log.max_scroll_y:
                            break
                        await pilot.pause(0.05)
                    self.assertGreater(log.max_scroll_y, 0)
                    self.assertEqual(log.scroll_y, log.max_scroll_y)
                    self.assertGreaterEqual(results.content_region.bottom, log.region.bottom)
                    self.assertIn("Log line 39", log.lines[-1].text)
                    log.scroll_home(animate=False, immediate=True)
                    app._received("Newest log line")
                    await pilot.pause(0.2)
                    self.assertEqual(log.scroll_y, log.max_scroll_y)
                    self.assertIn("Newest log line", log.lines[-1].text)

    async def test_quick_check_shows_elapsed_seconds_while_disabled(self):
        from textual.widgets import Button
        from tui import GoogleAITUI
        from tui_core import Outcome

        for size in ((90, 20), (110, 35)):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as directory:
                app = GoogleAITUI(repo=Path(directory))
                async with app.run_test(size=size) as pilot:
                    button = app.query_one("#quickstart", Button)
                    with patch.object(app, "run_stage") as run_stage:
                        app._start(1, False)
                        self.assertTrue(button.disabled)
                        self.assertEqual(str(button.label), "Checking offers… 0s")
                        with patch("tui.time.monotonic", return_value=app._started_at + 42.5):
                            app._refresh_elapsed()
                        self.assertEqual(str(button.label), "Checking offers… 42s")
                        await pilot.click("#quickstart")
                        run_stage.assert_called_once_with(1)
                    app._finished(1, Outcome("cancelled", "Check stopped", ""), None)
                    self.assertFalse(button.disabled)
                    self.assertFalse(button.has_class("checking"))
                    self.assertEqual(str(button.label), "Check Device & Offers")

    async def test_android_details_are_visible_and_reset_on_new_check(self):
        from textual.widgets import Static
        from tui import GoogleAITUI

        for size in ((90, 20), (110, 35)):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as directory:
                app = GoogleAITUI(repo=Path(directory))
                async with app.run_test(size=size) as pilot:
                    card = app.query_one("#device", Static)
                    app._received("  Device      emulator-5554")
                    app._received("  Android     12 (SDK 31), ABI x86_64")
                    await pilot.pause()
                    self.assertIn("Android 12 · SDK 31 · x86_64", card.render().plain)
                    self.assertEqual(card.tooltip, "Android 12 · SDK 31 · x86_64")
                    self.assertGreaterEqual(card.content_region.width, len("Android 12 · SDK 31 · x86_64"))
                    with patch.object(app, "run_stage"):
                        app._start(1, False)
                    self.assertIsNone(card.tooltip)
                    self.assertNotIn("Android 12", card.render().plain)
                    app._received("Device emulator-5556")
                    self.assertEqual(card.tooltip, "Android connected (ADB)")

    async def test_plan_a_approvals_show_charge_warning_without_promising_a_price(self):
        from textual.widgets import Static
        from tui import Approval, GoogleAITUI

        for step in (2, 3, 4):
            with self.subTest(step=step), tempfile.TemporaryDirectory() as directory:
                app = GoogleAITUI(repo=Path(directory))
                with patch("tui.subprocess.Popen") as launch:
                    async with app.run_test(size=(110, 35)) as pilot:
                        app._offer_check_ready = True
                        app._offer_ready_account = "selected@example.test"
                        app._offer_ready_device = "emulator-5554"
                        app._confirm_stage(step, False)
                        await pilot.pause()
                        self.assertIsInstance(app.screen, Approval)
                        wording = str(app.screen.query_one("#approval_message", Static).render())
                        self.assertIn("charge your payment method", wording)
                        self.assertIn("renewal date", wording)
                        self.assertNotIn("US$2.89", wording)
                        if step == 3:
                            self.assertIn("an unexpected charge due today, cancel", wording)
                        await pilot.click("#cancel")
                        await pilot.pause()
                    launch.assert_not_called()

    async def test_step_click_requires_approval_before_subprocess(self):
        from tui import GoogleAITUI, Approval

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory), selected_step=3)
            with patch.object(app, "_poll_connection"), patch.object(app, "_start") as start:
                async with app.run_test(size=(110, 35)) as pilot:
                    app._offer_check_ready = True
                    app._offer_ready_account = "selected@example.test"
                    app._offer_ready_device = "emulator-5554"
                    app._update_run_mode()
                    await pilot.click("#tab_ultra")
                    await pilot.pause()
                    if not app.advanced_visible:
                        app.advanced_pressed()
                    await pilot.pause()
                    await pilot.pause()
                    await pilot.click("#run")
                    await pilot.pause()
                    self.assertIsInstance(app.screen, Approval)
                    start.assert_not_called()
                    # Exercise the focused confirmation button through the keyboard,
                    # independent of Windows mouse-event scheduling.
                    app.screen.query_one("#approve").focus()
                    await pilot.press("enter")
                    for _ in range(30):
                        await pilot.pause(0.1)
                        if start.called:
                            break
                    start.assert_called_once_with(3, False)
                    await pilot.click("#run")
                    await pilot.pause()
                    self.assertIsInstance(app.screen, Approval)
                    await pilot.click("#cancel")
                    await pilot.pause()
                    start.assert_called_once_with(3, False)

    async def test_native_paid_steps_require_verified_identity_and_approval_not_catalogue(self):
        from textual.widgets import Button
        from tui import GoogleAITUI, Approval, SetupNotice

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory), selected_step=2)
            app.windows_mode = False
            with patch.object(app, "_poll_connection"), \
                 patch.object(app, "_account_runtime_value", return_value=json.dumps({
                     "status": "account_unverified",
                 })) as lookup, patch.object(app, "run_stage") as run:
                async with app.run_test(size=(110, 35)) as pilot:
                    app._update_run_mode()
                    self.assertFalse(app.query_one("#run", Button).disabled)
                    app._start(2, False)
                    self.assertFalse(app.busy)
                    run.assert_not_called()
                    await pilot.click("#tab_ultra")
                    await pilot.pause()
                    if not app.advanced_visible:
                        app.advanced_pressed()
                    await pilot.pause()
                    await pilot.pause()
                    app.action_run_selected()
                    await app.workers.wait_for_complete()
                    await pilot.pause()
                    self.assertIsInstance(app.screen, SetupNotice)
                    self.assertFalse(app._offer_check_ready)
                    run.assert_not_called()
                    lookup.return_value = json.dumps({
                        "status": "ready", "account": "verified@example.test", "serial": "fixture-device",
                    })
                    app.screen.dismiss(False)
                    await pilot.pause()
                    app.action_run_selected()
                    await app.workers.wait_for_complete()
                    await pilot.pause()
                    self.assertIsInstance(app.screen, Approval)
                    run.assert_not_called()
                    app.screen.dismiss(False)
                    await pilot.pause()
                    run.assert_not_called()

    async def test_offer_check_without_verified_matching_account_stays_locked(self):
        from tui import GoogleAITUI
        from tui_core import Outcome
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            async with app.run_test(size=(110, 35)):
                app._verified_account = "first@example.com"
                app._finished(1, Outcome("listed", "Offers loaded", "Review"),
                              {"offers": [{"id": "test"}], "detected_play_account": "other@example.com"})
                self.assertFalse(app._offer_check_ready)

    async def test_listed_offers_require_manual_stage_selection_and_separate_approval(self):
        from textual.widgets import Button
        from tui import GoogleAITUI, Approval, SetupNotice
        from tui_core import Outcome
        for size in ((110, 35), (90, 20)):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as directory:
                app = GoogleAITUI(repo=Path(directory))
                with patch.object(GoogleAITUI, "run_stage") as run:
                    async with app.run_test(size=size) as pilot:
                        app._received("Device emulator-5554")
                        app._verified_account = "test@example.com"
                        app._finished(1, Outcome("listed", "Offers loaded", "Review"), {
                            "offers": [{"id": "12months-eft", "micros": "0"}],
                            "detected_play_account": "test@example.com"})
                        await pilot.pause()
                        self.assertIsInstance(app.screen, SetupNotice)
                        run.assert_not_called()
                        await pilot.click("#notice_close")
                        await pilot.pause()
                        run.assert_not_called()
                        app._confirm_stage(2, False)
                        await pilot.pause()
                        self.assertIsInstance(app.screen, Approval)
                        run.assert_not_called()
                        await pilot.click("#cancel")
                        await pilot.pause()
                        self.assertEqual(str(app.query_one("#quickstart", Button).label), "Check Device & Offers")

    async def test_local_launch_failure_shows_safe_cause_in_technical_details(self):
        from tui import GoogleAITUI
        from textual.widgets import RichLog

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            async with app.run_test(size=(90, 20)) as pilot:
                app._record_internal_diagnostic(
                    safe_launch_diagnostic(FileNotFoundError(
                        "setup_env.py is missing from C:/Users/private@example.com"))
                )
                self.assertIn("Required toolkit file missing: setup_env.py", app._last_output[-1])
                self.assertNotIn("private@example.com", app._last_output[-1])
                self.assertFalse(app._run_output)
                app.action_toggle_debug()
                await pilot.pause()
                self.assertGreater(len(app.query_one("#debug_log", RichLog).lines), 0)

    async def test_cli_marker_is_never_shown_raw_in_debug_or_status(self):
        from textual.widgets import Static
        from tui import GoogleAITUI

        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            async with app.run_test(size=(90, 20)) as pilot:
                app.action_toggle_debug()
                app._received("EPLUS_ISSUE:launch_failed")
                self.assertEqual(app._run_output[-1], "EPLUS_ISSUE:launch_failed")
                self.assertIn("Could not open Google Play checkout", app._last_output[-1])
                self.assertNotIn("EPLUS_ISSUE:", app._last_output[-1])
                result = outcome_for_stage(3, 0, {"status": "launch_failed"})
                with patch.object(app, "_set_status", wraps=app._set_status) as status, \
                     patch.object(app, "_set_message", wraps=app._set_message) as message:
                    app._finished(3, result, {"status": "launch_failed"})
                await pilot.pause()
                status.assert_called_with("Could not open Google Play checkout")
                shown_message = message.call_args.args[0]
                self.assertIn("Google Play", shown_message)
                self.assertNotIn("EPLUS_ISSUE:", shown_message)

    async def test_all_step_one_failures_show_actionable_notice(self):
        from tui import GoogleAITUI, SetupNotice
        from tui_core import Outcome

        for code in ("app_not_started", "activity_lookup_failed",
                     "missing_report", "tool_error", "exception", "unknown"):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as directory:
                app = GoogleAITUI(repo=Path(directory))
                async with app.run_test(size=(90, 20)) as pilot:
                    app._finished(1, Outcome(code, "Cannot complete check",
                                            "Check Android setup and try the read-only check again."), None)
                    await pilot.pause()
                    self.assertIsInstance(app.screen, SetupNotice)
                    self.assertIn("Android", app.screen.instruction)
                    await pilot.click("#notice_close")

    async def test_setup_error_shows_actionable_notice(self):
        from tui import GoogleAITUI, SetupNotice
        from tui_core import cli_issue_outcome
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            async with app.run_test(size=(90, 20)) as pilot:
                app._finished(1, cli_issue_outcome(["EPLUS_ISSUE:device_missing"], 1), None)
                await pilot.pause()
                self.assertIsInstance(app.screen, SetupNotice)
                self.assertIn("ADB", app.screen.instruction)
                await pilot.click("#notice_close")

    async def test_missing_app_notice_opens_play_only_after_button_press(self):
        from textual.widgets import Button, Static
        from tui import GoogleAITUI, MissingAppNotice
        from tui_core import cli_issue_outcome

        for size, launch_result, expected in (
            ((90, 20), "opened", "install or enable Google One"),
            ((110, 35), "store_unavailable", "Google Play is missing or disabled"),
        ):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as directory:
                app = GoogleAITUI(repo=Path(directory))
                async with app.run_test(size=size) as pilot:
                    app._checked_device = "emulator-5554"
                    with patch("tui.open_google_one_listing", return_value=launch_result) as open_listing:
                        app._finished(1, cli_issue_outcome(["EPLUS_ISSUE:app_missing"], 1), None)
                        await pilot.pause()
                        self.assertIsInstance(app.screen, MissingAppNotice)
                        open_listing.assert_not_called()
                        self.assertTrue(await pilot.click("#open_google_play"))
                        await app.workers.wait_for_complete()
                    await pilot.pause()
                    open_listing.assert_called_once_with("emulator-5554")
                    self.assertIn(expected, str(app.screen.query_one("#app_notice_instruction", Static).render()))
                    self.assertEqual(app.screen.query_one("#open_google_play", Button).disabled,
                                     launch_result == "opened")
                    self.assertTrue(await pilot.click("#notice_close"))

    async def test_next_checkout_action_is_visible_outside_advanced(self):
        from textual.widgets import Button
        from tui import GoogleAITUI, Approval
        from tui_core import Outcome
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            with patch.object(GoogleAITUI, "run_stage") as run:
                async with app.run_test(size=(110, 35)) as pilot:
                    app._offer_check_ready = True
                    app._offer_ready_account = "selected@example.test"
                    app._offer_ready_device = "emulator-5554"
                    app.sequence = True
                    app.current_step = 2
                    app._history_account = "selected@example.test"
                    app._run_checkout_device = "emulator-5554"
                    app._finished(2, Outcome("checkout_requested", "Check Google Play", "Verify", True), {})
                    await pilot.pause()
                    self.assertFalse(app.query_one("#workflow_actions").display)
                    self.assertTrue(app.query_one("#next", Button).display)
                    await pilot.click("#next")
                    await pilot.pause()
                    self.assertIsInstance(app.screen, Approval)
                    run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
