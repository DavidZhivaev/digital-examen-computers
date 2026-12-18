import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_raw_inspection import ROOT, de_common
import de_freeze
import de_tabs


class FreezeTests(unittest.TestCase):
    def test_suspend_resume_and_reboot_reconciliation(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(de_freeze, "FLAG", Path(directory) / "frozen"), \
                patch.object(de_freeze, "_applied", None), \
                patch.object(de_freeze.subprocess, "run") as run:
            run.return_value.returncode = 0
            de_freeze.apply(True)
            self.assertTrue(de_freeze.frozen())
            self.assertIn("stop", run.call_args.args[0])
            self.assertNotIn("de-agent.service", run.call_args.args[0])
            self.assertNotIn("de-update.service", run.call_args.args[0])
            self.assertIn("de-chromium-lock.service", run.call_args.args[0])
            self.assertIn("de-update-request.service", run.call_args.args[0])
            de_freeze.apply(True)
            self.assertEqual(run.call_count, 1)
            de_freeze._applied = None
            de_freeze.apply(True)
            self.assertEqual(run.call_count, 2)
            de_freeze.apply(False)
            self.assertFalse(de_freeze.frozen())
            self.assertIn("start", run.call_args.args[0])
            self.assertIn("de-screen.service", run.call_args.args[0])
            self.assertIn("de-net.service", run.call_args.args[0])

    def test_failed_systemd_request_is_retried(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(de_freeze, "FLAG", Path(directory) / "frozen"), \
                patch.object(de_freeze, "_applied", None), \
                patch.object(de_freeze.subprocess, "run") as run:
            run.return_value.returncode = 1
            de_freeze.apply(True)
            de_freeze.apply(True)
            self.assertEqual(run.call_count, 2)
            self.assertTrue(de_freeze.frozen())

    def test_tabs_are_not_collected_when_frozen(self):
        with patch.object(de_freeze, "frozen", return_value=True), \
                patch.object(de_tabs.de_lesson_activity, "record") as record:
            answer = de_tabs.process(1000, {"profile": "a" * 32, "tabs": [], "lesson_requests": {}})
            self.assertFalse(answer["tracking"])
            self.assertIsNone(answer["rules"])
            record.assert_not_called()

    def test_autostart_cannot_resume_suspended_services(self):
        for unit in de_freeze.UNITS:
            with self.subTest(unit=unit):
                self.assertIn("ConditionPathExists=!/var/lib/digital-examen/frozen",
                              (ROOT / "systemd" / unit).read_text())

    def test_frozen_heartbeat_uses_the_same_identity_and_can_request_removal(self):
        import ast, secrets, socket, subprocess, time, urllib.error

        heartbeat = [node for node in ast.parse((ROOT / "bin/de-agent").read_text()).body
                     if isinstance(node, ast.FunctionDef) and node.name in ("heartbeat_loop", "run_heartbeat")]
        common = Mock()
        common.read_file.return_value = ""
        client = common.HeartbeatClient.return_value
        client.send.return_value = {"remove_agent": True, "computer": "5k-100-1"}
        run = Mock()
        namespace = dict(API="https://example.invalid", COMPUTER="5k-100-1", HEARTBEAT_INTERVAL=6,
                         HEARTBEAT_WAKE=Mock(), SCREEN_LOCK=Mock(),
                         socket=socket, urllib=urllib, secrets=secrets, de_freeze=SimpleNamespace(frozen=lambda: True),
                         de_common=common, time=time, subprocess=SimpleNamespace(run=run))
        exec(compile(ast.Module(body=heartbeat, type_ignores=[]), "de-agent", "exec"), namespace)
        namespace["heartbeat_loop"](frozen_only=True)
        client.close.assert_called_once_with()
        self.assertEqual(client.send.call_args.args[1],
                         {"computer": "5k-100-1", "online": True, "boot": None, "command_jobs": False})
        common.hostname_place.assert_not_called()
        common.current_user.assert_not_called()
        self.assertEqual(run.call_args.args[0][:3], ["systemd-run", "--unit=de-agent-removal", "--collect"])

    def test_frozen_start_keeps_other_threads_stopped_until_thaw(self):
        import ast, os

        main = next(node for node in ast.parse((ROOT / "bin/de-agent").read_text()).body
                    if isinstance(node, ast.FunctionDef) and node.name == "main")
        with tempfile.TemporaryDirectory() as directory:
            control = Path(directory) / "control.sock"
            tabs = Path(directory) / "tabs.sock"
            control.touch()
            tabs.touch()
            heartbeat = Mock()
            namespace = dict(URL="https://example.invalid", API="https://example.invalid", COMPUTER="5k-100-1",
                             write_mode=Mock(), heartbeat_loop=heartbeat, os=os,
                             de_freeze=SimpleNamespace(frozen=lambda: True, apply=Mock()),
                             de_control=SimpleNamespace(SOCKET=control), de_tabs=SimpleNamespace(SOCKET=tabs))
            exec(compile(ast.Module(body=[main], type_ignores=[]), "de-agent", "exec"), namespace)
            self.assertEqual(namespace["main"](), 0)
            heartbeat.assert_called_once_with(frozen_only=True)
            self.assertFalse(control.exists())
            self.assertFalse(tabs.exists())


class FrozenUpdateTests(unittest.TestCase):
    def test_temporary_proxy_error_is_retried_without_rewriting_git_config(self):
        import ast, os, re

        tree = ast.parse((ROOT / "bin/de-update").read_text())
        nodes = [node for node in tree.body if (
            isinstance(node, ast.FunctionDef) and node.name == "fetch_latest"
        ) or (isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "TEMPORARY_FETCH_ERROR" for target in node.targets
        ))]
        github = "https://github.com/DavidZhivaev/digital-examen-computers.git"
        run = Mock(side_effect=[(0, github), (128, "Could not resolve host: github.com"),
                                (128, "The requested URL returned error: 502"), (0, "")])
        sleep = Mock()
        ns = dict(os=os, re=re, run=run, BRANCH="main", GITHUB_REPO=github,
                  de_freeze=SimpleNamespace(frozen=lambda: False), time=SimpleNamespace(sleep=sleep), log=Mock())
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "de-update", "exec"), ns)
        self.assertEqual(ns["fetch_latest"](), (0, ""))
        self.assertTrue(ns["USED_UPDATE_PROXY"])
        self.assertEqual(run.call_args_list[1].args[0], ["git", "fetch", "--quiet", "origin", "main"])
        self.assertEqual(run.call_args_list[2], run.call_args_list[3])
        self.assertEqual(run.call_args.kwargs["env"]["https_proxy"], "http://127.0.0.1:3130")
        sleep.assert_called_once_with(2)

    def function(self):
        import ast, os, signal, subprocess, time
        tree = ast.parse((ROOT / "bin/de-update").read_text())
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "run")
        ns = dict(os=os, signal=signal, subprocess=subprocess, time=time, de_freeze=de_freeze, REPO_DIR="/tmp")
        exec(compile(ast.Module(body=[node], type_ignores=[]), "de-update", "exec"), ns)
        return ns["run"], ns

    def test_update_fetch_does_not_start_while_frozen(self):
        run, ns = self.function()
        with patch.object(de_freeze, "frozen", return_value=True), \
                patch.object(ns["subprocess"], "Popen") as start:
            self.assertEqual(run(["git", "fetch", "origin", "main"])[0], 125)
            start.assert_not_called()

    def test_freeze_cancels_the_whole_active_fetch_process_group(self):
        run, ns = self.function()
        with patch.object(de_freeze, "frozen", side_effect=[False, True]), \
                patch.object(ns["subprocess"], "Popen") as start, \
                patch.object(ns["os"], "killpg") as kill:
            start.return_value.pid = 424242
            start.return_value.communicate.return_value = (b"", None)
            self.assertEqual(run(["git", "fetch", "origin", "main"])[0], 125)
            kill.assert_called_once_with(424242, ns["signal"].SIGTERM)
            self.assertTrue(start.call_args.kwargs["start_new_session"])
