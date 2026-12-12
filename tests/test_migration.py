"""Run the actual binary switch and the DNF recovery paths on a temporary filesystem."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from test_adoption import (TMUX, NETBIRD, OLD, VENDOR, NEW, adapter, adoption,
                           netbird, plan, root, rpm, vendor_recipe)
from test_external import fake_tree, recipe
import maintenance
import native


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.work = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.prefix = self.work / "usr/local"
        self.system = self.work / "usr/bin"
        self.state = self.work / "state"
        self.config = self.work / "dnf.conf"
        self.orig = "[main]\nexclude=kernel*\nbest=True\n"
        self.config.write_text(self.orig)
        self.prefix.mkdir(parents=True)
        self.system.mkdir(parents=True)
        for mod, name, value in [(adapter, "PREFIX", self.prefix), (rpm, "STATE", self.state),
                                 (rpm, "SYSTEM_BIN", self.system), (rpm, "DNF_CONFIG", self.config)]:
            self.stack.enter_context(patch.object(mod, name, value))
        self.mock(rpm, "trusted_file")
        self.mock(rpm, "require_dnf")
        self.mock(maintenance, "directory")
        self.mock(adoption, "check_destinations")
        self.idle = self.mock(adoption, "idle_reason", return_value="")
        self.info = self.mock(rpm, "package_info", side_effect=self.package)
        self.command = self.mock(rpm, "command", return_value=SimpleNamespace(returncode=0))
        self.backup = self.mock(root, "save_backup", return_value=self.work / "backup.rpm")
        self.archive = self.mock(rpm, "verified_archive", return_value=NEW)
        self.mock(native, "download")
        self.materialize = self.mock(native, "materialize", side_effect=fake_tree)
        self.mock(netbird, "cli_version", side_effect=lambda path: "v" + self.current.version)
        self.mock(netbird, "daemon_status", side_effect=lambda: ("v" + self.current.version, True))
        self.ready = self.mock(netbird, "wait_ready", return_value="a" * 32)
        self.current = None
        self.transactions = []
        self.dnf = self.mock(root, "transaction", side_effect=self.transact)

    def mock(self, module, name, **kwargs):
        return self.stack.enter_context(patch.object(module, name, **kwargs))

    def package(self, tool):
        self.assertEqual(self.current.name, tool)
        return self.current

    def set_installed(self, package):
        if self.current:
            (self.system / self.current.name).unlink()
        self.current = package
        if package:
            entry = self.system / package.name
            if package.name == "tmux":
                entry.write_text("#!/bin/sh\necho 'tmux 3.3a'\n")
            else:
                entry.write_text("vendor binary")
            entry.chmod(0o755)

    def transact(self, tool, old, target, archive, before_write=None):
        self.assertEqual(old, self.current)
        if before_write:
            before_write()
        self.transactions.append((old, target))
        self.set_installed(target)

    def tmux_plan(self):
        self.set_installed(OLD)
        inv = adoption.observe("tmux", TMUX)
        self.assertEqual(inv["management"]["state"], "migrate", inv)
        self.assertEqual(inv["installedVersion"], "v3.3.1")
        self.assertEqual(inv["capabilities"], ["probe", adoption.CHECK, adoption.ADOPT])
        return plan("tmux", inv, "v3.8.0")

    def tmux(self, task):
        root.apply("tmux", TMUX, task, recipe("tmux", task["targetVersion"]))

    def test_busy_or_conflicting_inputs_never_remove_rpm(self):
        t = self.tmux_plan()
        self.idle.return_value = "existing sessions"
        result = adoption.handle("tmux", TMUX, t)
        self.assertEqual(result["status"], "waiting-idle")
        with self.assertRaises(adoption.Busy):
            self.tmux(t)
        self.backup.assert_not_called()
        self.idle.return_value = ""
        for modified in (dict(t, targetVersion="v3.2.0"), dict(t, adoption=None),
                         dict(t, adoption=dict(t["adoption"], digest="b" * 64)), dict(t, action="update")):
            with self.assertRaises(ValueError):
                self.tmux(modified)
        self.command.return_value.returncode = 1
        blocked = adoption.handle("tmux", TMUX, dict(t, action=adoption.CHECK))
        self.assertEqual(blocked["status"], "conflict")
        self.assertNotIn(adoption.ADOPT, blocked["data"]["capabilities"])
        self.assertIn("依赖", blocked["summary"])
        self.command.return_value.returncode = 0
        self.backup.side_effect = ValueError("backup unavailable")
        with self.assertRaisesRegex(ValueError, "backup"):
            self.tmux(t)
        self.dnf.assert_not_called()
        self.assertEqual(self.config.read_text(), self.orig)

    def test_migrate_update_rollback_and_busy_recheck(self):
        task = self.tmux_plan()
        self.tmux(task)
        self.backup.assert_called_once_with(OLD)
        self.assertEqual(self.transactions, [(OLD, None)])
        self.assertFalse((self.system / "tmux").exists())
        self.assertTrue((self.prefix / "bin/tmux").is_symlink())
        self.assertIn("kernel* tmux", self.config.read_text())
        inv = adoption.observe("tmux", TMUX)
        self.assertEqual(inv["management"]["state"], "managed")
        self.assertEqual(inv["installedVersion"], "v3.8.0")
        self.assertNotIn(adoption.ADOPT, inv["capabilities"])
        with self.assertRaises(ValueError):
            self.tmux(task)
        rollback = {"tool": "tmux", "action": "rollback", "targetVersion": "v3.7.0"}
        self.idle.return_value = "detached server"
        with self.assertRaises(adoption.Busy):
            self.tmux(rollback)
        self.idle.return_value = ""
        self.tmux(rollback)
        self.assertEqual(adoption.observe("tmux", TMUX)["runningVersion"], "v3.7.0")
        self.tmux(dict(rollback, action="update", targetVersion="v3.8.0"))
        self.assertEqual(adoption.observe("tmux", TMUX)["runningVersion"], "v3.8.0")
        self.assertEqual(self.transactions, [(OLD, None)])
        self.config.write_text(self.orig)
        self.assertIn("排除", adoption.observe("tmux", TMUX)["management"]["reason"])
        self.config.write_text(rpm.dnf_exclusion(self.orig, "tmux"))
        with (self.prefix / "bin/tmux").open("a") as stream:
            stream.write("# altered while retaining the same version\n")
        self.assertIn("内容已变化", adoption.observe("tmux", TMUX)["management"]["reason"])

    def test_native_fresh_install_without_dnf_and_ambiguous_entry(self):
        task = {"tool": "tmux", "action": "install", "targetVersion": "v3.8.0"}
        self.tmux(task)
        self.dnf.assert_not_called()
        self.assertEqual(self.config.read_text(), self.orig)
        self.set_installed(OLD)
        inv = adoption.observe("tmux", TMUX)
        self.assertIn("多个", inv["management"]["reason"])
        self.assertNotIn("update", inv["capabilities"])

    def test_new_session_before_commit_yields_no_changes(self):
        t = self.tmux_plan()
        def compete(*args):
            self.idle.return_value = "new client"
            return self.transact(*args)
        self.dnf.side_effect = compete
        with self.assertRaises(adoption.Busy):
            self.tmux(t)
        self.assertEqual(self.transactions, [])
        self.assertEqual(self.current, OLD)
        self.assertEqual(self.config.read_text(), self.orig)

    def test_activity_after_removal_restores_old_rpm_and_never_auto_retries(self):
        t = self.tmux_plan()
        def compete(*args):
            self.transact(*args)
            self.idle.return_value = "new client"
        self.dnf.side_effect = compete
        with self.assertRaisesRegex(ValueError, "已恢复"):
            self.tmux(t)
        self.assertEqual(self.transactions, [(OLD, None), (None, OLD)])
        self.assertEqual(self.config.read_text(), self.orig)
        self.assertFalse((self.prefix / "bin/tmux").exists())

    def test_readback_failure_restores_original_entry_and_settings(self):
        task = self.tmux_plan()
        with patch.object(adapter, "inspect", return_value=({}, False)):
            with self.assertRaisesRegex(ValueError, "已恢复"):
                self.tmux(task)
        self.assertEqual(self.transactions, [(OLD, None), (None, OLD)])
        self.assertEqual(self.current, OLD)
        self.assertFalse(os.path.lexists(self.prefix / "bin/tmux"))
        self.assertEqual(self.config.read_text(), self.orig)

    def adopt_netbird(self):
        self.set_installed(VENDOR)
        inv = adoption.observe("netbird", NETBIRD)
        self.assertEqual(inv["management"]["state"], "adopt", inv)
        task = plan("netbird", inv, "v" + NEW.version)
        root.apply("netbird", NETBIRD, task, vendor_recipe())
        self.assertIn("kernel* netbird", self.config.read_text())
        self.assertEqual(self.transactions, [])
        self.assertEqual(self.current, VENDOR)
        self.backup.assert_not_called()
        self.assertEqual(adoption.observe("netbird", NETBIRD)["management"]["state"], "managed")
        return {"tool": "netbird", "action": "update", "targetVersion": "v" + NEW.version}

    def test_netbird_in_place_then_update_and_detect_drift(self):
        task = self.adopt_netbird()
        root.apply("netbird", NETBIRD, task, vendor_recipe())
        self.backup.assert_called_once_with(VENDOR)
        self.assertEqual(self.transactions, [(VENDOR, NEW)])
        self.assertEqual(adoption.observe("netbird", NETBIRD)["runningVersion"], "v" + NEW.version)
        self.set_installed(VENDOR)
        self.assertIn("外部", adoption.observe("netbird", NETBIRD)["management"]["reason"])
        self.set_installed(NEW)
        self.config.write_text(self.orig)
        self.assertIn("排除", adoption.observe("netbird", NETBIRD)["management"]["reason"])

    def test_netbird_missing_command_with_existing_unit_or_rpm_cannot_install(self):
        with patch.object(netbird, "command") as command:
            loaded = SimpleNamespace(returncode=0, stdout="loaded")
            missing = SimpleNamespace(returncode=0, stdout="not-found")
            command.return_value = loaded
            inv = adoption.observe("netbird", NETBIRD)
            self.assertNotIn("install", inv["capabilities"])
            self.assertIn("服务", inv["management"]["reason"])
            command.side_effect = [missing, SimpleNamespace(returncode=0, stderr="")]
            self.assertNotIn("install", adoption.observe("netbird", NETBIRD)["capabilities"])
            command.side_effect = [missing, SimpleNamespace(returncode=1, stderr="")]
            self.assertIn("install", adoption.observe("netbird", NETBIRD)["capabilities"])

    def test_netbird_loss_of_management_rolls_back_offline(self):
        task = self.adopt_netbird()
        self.ready.side_effect = lambda version, *args, **kwargs: self.check_healthy(version)
        with self.assertRaisesRegex(ValueError, "已恢复"):
            root.apply("netbird", NETBIRD, task, vendor_recipe())
        self.assertEqual(self.transactions, [(VENDOR, NEW), (NEW, VENDOR)])
        record = json.loads(rpm.marker_path("netbird").read_bytes())
        self.assertEqual(record["identity"], VENDOR.identity)
        self.assertEqual(self.current, VENDOR)
        self.assertIn("netbird", self.config.read_text())

    def check_healthy(self, version):
        if version == "v" + NEW.version:
            raise ValueError("lost connection")
        return "a" * 32

    def test_netbird_failed_recovery_is_unknown(self):
        task = self.adopt_netbird()
        self.ready.side_effect = ["a" * 32, "a" * 32, ValueError("no VPN"), ValueError("still down")]
        with self.assertRaises(root.RecoveryNeeded):
            root.apply("netbird", NETBIRD, task, vendor_recipe())

    def test_netbird_preflight_failure_does_not_install_or_restart(self):
        task = self.adopt_netbird()
        self.dnf.side_effect = ValueError("dependency conflict")
        with self.assertRaisesRegex(ValueError, "dependency conflict"):
            root.apply("netbird", NETBIRD, task, vendor_recipe())
        self.dnf.assert_called_once()
        self.command.assert_not_called()
        self.assertEqual(self.current, VENDOR)
