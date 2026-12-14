"""Run the actual binary switch and the DNF recovery paths on a temporary filesystem."""
from contextlib import ExitStack
import errno
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from test_adoption import (TMUX, NETBIRD, OLD, VENDOR, NEW, adapter, adoption,
                           netbird, plan, root, rpm, vendor_recipe)
from test_external import fake_tree, recipe
import maintenance
import native

save_backup = root.save_backup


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
        self.command = self.mock(rpm, "command", side_effect=self.rpm_command, return_value=SimpleNamespace(returncode=0))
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

    def rpm_command(self, *args, **kwargs):
        if args[:3] == ("/usr/bin/rpm", "-q", "--quiet"):
            return SimpleNamespace(returncode=int(self.current is None), stderr="")
        return self.command.return_value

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

    def test_repeated_install_skips_only_the_exact_managed_version(self):
        task = {"tool": "tmux", "action": "install", "targetVersion": "v3.8.0"}
        self.tmux(task)
        inv = adoption.observe("tmux", TMUX)
        self.assertNotIn("install", inv["capabilities"])
        self.assertEqual(adoption.handle("tmux", TMUX, task)["status"], "skipped")
        self.tmux(task)
        self.materialize.assert_called_once()
        self.dnf.assert_not_called()
        for changed in (dict(inv, management={"state": "blocked"}),
                        dict(inv, management={"state": "migrate"}),
                        dict(inv, runningVersion="v3.7.0"), dict(inv, installedVersion="v3.7.0")):
            self.assertEqual(adoption.decide(task, changed)[0], "conflict")
        with self.assertRaises(ValueError):
            self.tmux(dict(task, targetVersion="v3.9.0"))
        self.materialize.assert_called_once()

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

    def test_tmux_launch_is_blocked_at_exchange_and_released_afterward(self):
        self.tmux(self.tmux_plan())
        entry = self.prefix / "bin/tmux"
        exchange = maintenance.exchange

        def compete(a, b):
            with self.assertRaises(OSError) as error:
                subprocess.run([entry, "-V"], capture_output=True, check=True)
            self.assertEqual(error.exception.errno, errno.ETXTBSY)
            exchange(a, b)

        for action, version in (("rollback", "v3.7.0"), ("update", "v3.8.0")):
            with patch.object(maintenance, "exchange", side_effect=compete) as switch:
                self.tmux({"tool": "tmux", "action": action, "targetVersion": version})
                switch.assert_called_once()
            self.assertEqual(adapter.observed_version("tmux", entry), version)

    def test_tmux_rpm_entry_is_guarded_until_removal(self):
        task = self.tmux_plan()

        def compete(tool, current, target, archive, before_write):
            before_write()
            with self.assertRaises(OSError) as error:
                subprocess.run([self.system / "tmux", "-V"], capture_output=True, check=True)
            self.assertEqual(error.exception.errno, errno.ETXTBSY)
            self.transact(tool, current, target, archive)

        self.dnf.side_effect = compete
        self.tmux(task)
        self.assertEqual(self.transactions, [(OLD, None)])

    def test_tmux_busy_candidate_during_recovery_is_not_switched_again(self):
        self.tmux(self.tmux_plan())
        task = {"tool": "tmux", "action": "rollback", "targetVersion": "v3.7.0"}
        entry = self.prefix / "bin/tmux"
        original = adoption.inspect_binary

        def fail_readback(tool, prefix, observed):
            original(tool, prefix, observed)
            if observed["installedVersion"] == task["targetVersion"]:
                guard.side_effect = adoption.Busy("candidate is in use")
                raise ValueError("readback failed")

        with patch.object(adoption, "inspect_binary", side_effect=fail_readback), \
                patch.object(root, "block_launches", wraps=root.block_launches) as guard:
            with self.assertRaises(root.RecoveryNeeded):
                self.tmux(task)
        self.assertEqual(adapter.observed_version("tmux", entry), task["targetVersion"])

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
        self.backup.assert_any_call(VENDOR)
        self.assertEqual(self.transactions, [(VENDOR, NEW)])
        self.assertEqual(adoption.observe("netbird", NETBIRD)["runningVersion"], "v" + NEW.version)
        self.set_installed(VENDOR)
        self.assertIn("外部", adoption.observe("netbird", NETBIRD)["management"]["reason"])
        self.set_installed(NEW)
        self.config.write_text(self.orig)
        self.assertIn("排除", adoption.observe("netbird", NETBIRD)["management"]["reason"])

    def test_netbird_missing_command_with_existing_unit_or_rpm_cannot_install(self):
        self.command.side_effect = None
        with patch.object(netbird, "command") as command:
            loaded = SimpleNamespace(returncode=0, stdout="loaded")
            missing = SimpleNamespace(returncode=0, stdout="not-found")
            command.return_value = loaded
            inv = adoption.observe("netbird", NETBIRD)
            self.assertNotIn("install", inv["capabilities"])
            self.assertIn("服务", inv["management"]["reason"])
            command.return_value = missing
            self.command.return_value = SimpleNamespace(returncode=0, stderr="")
            self.assertNotIn("install", adoption.observe("netbird", NETBIRD)["capabilities"])
            self.command.return_value = SimpleNamespace(returncode=1, stderr="")
            self.assertIn("install", adoption.observe("netbird", NETBIRD)["capabilities"])

    def test_netbird_reuses_version_only_for_saved_active_instance(self):
        self.adopt_netbird()
        with patch.object(netbird, "daemon_status", return_value=("", False)), \
                patch.object(netbird, "active_invocation", return_value="a" * 32) as current:
            self.assertEqual(adoption.observe("netbird", NETBIRD)["runningVersion"], "v" + VENDOR.version)
            for changed in ("", "b" * 32):
                current.return_value = changed
                self.assertNotIn("runningVersion", adoption.observe("netbird", NETBIRD))

    def test_netbird_absence_requires_rpm_database_confirmation(self):
        self.command.side_effect = None
        for code, stderr in ((0, ""), (1, "database error"), (2, "")):
            self.command.return_value = SimpleNamespace(returncode=code, stderr=stderr)
            with self.subTest(code=code), self.assertRaises(root.RecoveryNeeded):
                root.restore_rpm("netbird", None, None, NEW)
        self.dnf.assert_not_called()
        self.command.return_value = SimpleNamespace(returncode=1, stderr="")
        root.restore_rpm("netbird", None, None, NEW)
        self.command.assert_called_with("/usr/bin/rpm", "-q", "--quiet", "netbird")
        # Even an apparently successful erase may have left a database entry.
        self.set_installed(NEW)
        self.command.return_value = SimpleNamespace(returncode=0, stderr="")
        with self.assertRaises(root.RecoveryNeeded):
            root.restore_rpm("netbird", None, None, NEW)
        self.assertEqual(self.transactions, [(NEW, None)])

    def test_netbird_adoption_sync_failure_removes_new_marker_and_hold(self):
        self.set_installed(VENDOR)
        task = plan("netbird", adoption.observe("netbird", NETBIRD), "v" + NEW.version)
        marker = rpm.marker_path("netbird")

        def fail_after_replace(directory):
            if directory == self.state and marker.exists():
                raise OSError("injected marker sync failure")

        with patch.object(maintenance, "sync_dir", side_effect=fail_after_replace):
            with self.assertRaisesRegex(OSError, "injected marker sync failure"):
                root.apply("netbird", NETBIRD, task, vendor_recipe())
        self.assertFalse(marker.exists())
        self.assertEqual(self.config.read_text(), self.orig)
        self.assertEqual(self.transactions, [])

    def test_netbird_partial_install_does_not_report_recovery(self):
        task = {"tool": "netbird", "action": "install", "targetVersion": "v" + NEW.version}

        def partial_install(*args):
            self.transact(*args)
            (self.system / "netbird").unlink()
            raise ValueError("RPM registered without entry")

        self.dnf.side_effect = partial_install
        with patch.object(netbird, "require_fresh_host"), self.assertRaises(root.RecoveryNeeded):
            root.apply("netbird", NETBIRD, task, vendor_recipe())
        self.assertEqual(self.transactions, [(None, NEW)])
        self.assertFalse(rpm.marker_path("netbird").exists())
        self.assertEqual(self.config.read_text(), self.orig)

    def test_netbird_first_install_recovery_requires_unit_removal(self):
        task = {"tool": "netbird", "action": "install", "targetVersion": "v" + NEW.version}
        self.ready.side_effect = ValueError("candidate not ready")

        def unit_state(*args, **kwargs):
            return SimpleNamespace(returncode=0, stdout="loaded" if self.transactions else "not-found")

        with patch.object(netbird, "command", side_effect=unit_state), self.assertRaises(root.RecoveryNeeded):
            root.apply("netbird", NETBIRD, task, vendor_recipe())
        self.assertEqual(self.transactions, [(None, NEW), (NEW, None)])
        self.assertFalse((self.system / "netbird").exists())
        self.assertEqual(self.config.read_text(), self.orig)

    def test_netbird_first_install_sync_failure_cleans_marker_and_rpm(self):
        task = {"tool": "netbird", "action": "install", "targetVersion": "v" + NEW.version}
        marker = rpm.marker_path("netbird")

        def fail_after_replace(directory):
            if directory == self.state and marker.exists():
                raise OSError("marker sync")

        with patch.object(netbird, "require_fresh_host"), \
                patch.object(maintenance, "sync_dir", side_effect=fail_after_replace):
            with self.assertRaisesRegex(ValueError, "已恢复"):
                root.apply("netbird", NETBIRD, task, vendor_recipe())
        self.assertEqual(self.transactions, [(None, NEW), (NEW, None)])
        self.assertFalse(marker.exists())
        self.assertEqual(self.config.read_text(), self.orig)

    def test_marker_failure_restores_previous_bytes_or_reports_uncertainty(self):
        self.adopt_netbird()
        marker = rpm.marker_path("netbird")
        original = marker.read_bytes()
        changed = b'{"identity":"replacement"}'
        with patch.object(maintenance, "sync_dir", side_effect=[OSError("sync"), None]):
            with self.assertRaisesRegex(OSError, "sync"), root.reversible_write(marker, original, changed):
                self.fail("write did not report the sync failure")
        self.assertEqual(marker.read_bytes(), original)
        with patch.object(maintenance, "sync_dir", side_effect=OSError("sync")):
            with self.assertRaises(root.RecoveryNeeded), root.reversible_write(marker, original, changed):
                self.fail("write did not report the sync failure")
        self.assertEqual(marker.read_bytes(), original)
        with self.assertRaises(root.RecoveryNeeded), root.reversible_write(marker, original, changed):
            marker.write_bytes(b"independent edit")
            raise ValueError("failure after edit")
        self.assertEqual(marker.read_bytes(), b"independent edit")

    def test_backup_parents_must_sync_even_on_retry(self):
        task = {"tool": "netbird", "action": "install", "targetVersion": "v" + NEW.version}
        self.backup.side_effect = save_backup
        folder = self.state / "backups"
        cached = folder / (NEW.identity + ".rpm")

        def require_synced(parent):
            if parent == entry.parent and entry.exists() and self.config.read_text() == self.orig:
                raise OSError("parent sync failed")

        with patch.object(netbird, "require_fresh_host"), \
                patch.object(native, "download", side_effect=lambda asset, path: path.write_bytes(b"verified RPM")):
            for entry in (self.state, folder, cached):
                for attempt in range(2):
                    with self.subTest(entry=entry.name, attempt=attempt), \
                            patch.object(maintenance, "sync_dir", side_effect=require_synced), \
                            self.assertRaisesRegex(OSError, "parent sync failed"):
                        root.apply("netbird", NETBIRD, task, vendor_recipe())
                    self.dnf.assert_not_called()
                    self.assertEqual(self.config.read_text(), self.orig)
            self.assertEqual(cached.read_bytes(), b"verified RPM")
            root.apply("netbird", NETBIRD, task, vendor_recipe())
            self.assertEqual(self.transactions, [(None, NEW)])

    def test_netbird_keeps_verified_candidate_for_offline_recovery(self):
        task = {"tool": "netbird", "action": "install", "targetVersion": "v" + NEW.version}
        self.backup.side_effect = save_backup
        with patch.object(netbird, "require_fresh_host"), \
                patch.object(native, "download", side_effect=lambda asset, path: path.write_bytes(b"verified RPM")):
            root.apply("netbird", NETBIRD, task, vendor_recipe())
        self.ready.assert_called_once_with(task["targetVersion"], False)
        cached = save_backup(NEW)
        self.assertEqual(cached, self.dnf.call_args.args[3])
        self.assertEqual(cached.read_bytes(), b"verified RPM")
        self.assertEqual(cached.stat().st_mode & 0o777, 0o600)
        self.assertEqual(cached.parent.stat().st_mode & 0o777, 0o700)
        another = self.work / "other.rpm"
        another.write_bytes(b"same metadata, different archive")
        with self.assertRaisesRegex(ValueError, "不一致"):
            save_backup(NEW, another)
        self.assertEqual(cached.read_bytes(), b"verified RPM")
        self.archive.return_value = VENDOR
        with self.assertRaisesRegex(ValueError, "不一致"):
            save_backup(NEW)
        self.command.assert_not_called()

    def test_netbird_loss_of_management_rolls_back_offline(self):
        task = self.adopt_netbird()
        self.ready.side_effect = self.check_healthy
        with self.assertRaisesRegex(ValueError, "已恢复"):
            root.apply("netbird", NETBIRD, task, vendor_recipe())
        self.assertEqual(self.transactions, [(VENDOR, NEW), (NEW, VENDOR)])
        record = json.loads(rpm.marker_path("netbird").read_bytes())
        self.assertEqual(record["identity"], VENDOR.identity)
        self.assertEqual(record["invocation"], "b" * 32)
        self.assertEqual(self.current, VENDOR)
        self.assertIn("netbird", self.config.read_text())

    def test_netbird_marker_drift_during_preflight_stops_before_transaction(self):
        task = self.adopt_netbird()
        marker = rpm.marker_path("netbird")
        edited = json.loads(marker.read_bytes())
        edited["invocation"] = "c" * 32

        def preflight(*args, **kwargs):
            marker.write_text(json.dumps(edited))
            return "c" * 32

        self.ready.side_effect = preflight
        with self.assertRaisesRegex(ValueError, "接管记录已变化"):
            root.apply("netbird", NETBIRD, task, vendor_recipe())
        self.assertEqual(self.transactions, [])
        self.assertEqual(json.loads(marker.read_bytes()), edited)
        self.assertEqual(self.current, VENDOR)

    def test_netbird_update_preserves_independent_marker_edit_after_replace(self):
        task = self.adopt_netbird()
        marker = rpm.marker_path("netbird")
        edited = b'{"identity":"independent edit"}'

        def edit_and_fail(directory):
            if directory == self.state and json.loads(marker.read_bytes())["identity"] == NEW.identity:
                marker.write_bytes(edited)
                raise OSError("marker directory sync failed")

        with patch.object(maintenance, "sync_dir", side_effect=edit_and_fail), \
                self.assertRaises(root.RecoveryNeeded):
            root.apply("netbird", NETBIRD, task, vendor_recipe())
        self.assertEqual(self.transactions, [(VENDOR, NEW), (NEW, VENDOR)])
        self.assertEqual(self.current, VENDOR)
        self.ready.assert_called_with("v" + VENDOR.version, True)
        self.assertEqual(marker.read_bytes(), edited)

    def test_netbird_update_preserves_marker_changed_during_health_check(self):
        task = self.adopt_netbird()
        marker = rpm.marker_path("netbird")
        edited = b'{"identity":"independent edit"}'

        def check(version, require_connection=True, timeout=90):
            if version == "v" + NEW.version:
                marker.write_bytes(edited)
                raise ValueError("lost connection")
            return "b" * 32

        self.ready.side_effect = check
        with self.assertRaises(root.RecoveryNeeded):
            root.apply("netbird", NETBIRD, task, vendor_recipe())
        self.assertEqual(self.transactions, [(VENDOR, NEW), (NEW, VENDOR)])
        self.ready.assert_called_with("v" + VENDOR.version, True)
        self.assertEqual(marker.read_bytes(), edited)

    def check_healthy(self, version, require_connection=True, timeout=90):
        if version == "v" + NEW.version and require_connection:
            raise ValueError("lost connection")
        return "b" * 32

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
