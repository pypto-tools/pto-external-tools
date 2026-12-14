"""Exercise CLI adoption and recovery entirely under a temporary prefix."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_adoption import adapter, adoption, catalog, plan, rpm
from test_external import recipe
import cli_adoption as cli
import cli_maintenance as root
import packages

POLICY = {"provider": "local-cli"}
TOOLS = ("claude-code", "antigravity")


def program(path, version):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x7fELF" + version.encode())
    path.chmod(0o755)


def version(tool, path):
    return path.read_bytes()[4:].decode()


def build(tool, approved, arch, dest):
    name, _, binary = adapter.TOOLS[tool]
    program(dest / binary, approved["version"])
    meta = "package.json" if tool == "claude-code" else ".pto-package.json"
    (dest / meta).write_text(json.dumps({"name": name, "version": approved["version"][1:]}))


class CliTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        tmp = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.prefix, self.system = tmp / "usr/local", tmp / "usr/bin"
        self.prefix.mkdir(parents=True)
        self.system.mkdir(parents=True)
        (self.system / "rpm").touch()
        self.patch(adapter, "PREFIX", self.prefix)
        self.patch(rpm, "SYSTEM_BIN", self.system)
        self.patch(cli, "DPKG_STATUS", tmp / "dpkg-status")
        self.patch(cli, "RPM_DATABASES", (tmp / "rpm", tmp / "sysimage-rpm"))
        self.patch(adapter, "observed_version", side_effect=version)
        self.download = self.patch(packages, "materialize", side_effect=build)
        self.query = self.patch(rpm, "command", side_effect=self.no_owner)
        self.foreign = set()
        # Map this temporary tree to root ownership and simulate trusted
        # ancestors without changing any real file permissions outside tmp.
        lstat = Path.lstat

        def owner(path):
            info = lstat(path)
            return SimpleNamespace(st_uid=123 if path in self.foreign else 0,
                                   st_mode=info.st_mode if path not in tmp.parents else stat.S_IFDIR | 0o755,
                                   st_dev=info.st_dev, st_ino=info.st_ino, st_ctime_ns=info.st_ctime_ns)

        self.patch(Path, "lstat", owner)
        self.patch(os, "geteuid", return_value=0)

    def patch(self, module, name, *args, **kwargs):
        return self.stack.enter_context(patch.object(module, name, *args, **kwargs))

    @staticmethod
    def no_owner(cmd, flag, path):
        if flag == "-qf":
            return subprocess.CompletedProcess([], 1, f"file {path} is not owned by any package\n", "")
        return subprocess.CompletedProcess([], 1, "", f"dpkg-query: no path found matching pattern {path}\n")

    def source(self, tool, current="v1.0.0", target="v2.0.0"):
        slot, entry, relative = adapter.paths(tool, self.prefix)
        program(entry, current)
        check = cli.handle(tool, POLICY, {"tool": tool, "action": adoption.CHECK})
        self.assertEqual(check["status"], "succeeded", check)
        inv = check["data"]
        self.assertEqual(inv["capabilities"], ["probe", adoption.CHECK, adoption.ADOPT])
        self.assertEqual(inv["management"]["digest"], rpm.file_digest(entry))
        self.assertEqual(inv["management"]["destination"], str(entry))
        self.assertNotIn("RPM", check["summary"])
        return slot, entry, relative, dict(plan(tool, inv, target), taskId="a" * 64)

    def apply(self, tool, action, target):
        task = dict(tool=tool, action=action, taskId="a" * 64, targetVersion=target)
        root.apply(tool, POLICY, task, recipe(tool, target))

    def test_policy_and_packaging(self):
        for tool, value in [("tmux", POLICY), ("codex-cli", POLICY), ("herdr", POLICY),
                            ("claude-code", dict(POLICY, path="/usr/bin"))]:
            with self.assertRaises(ValueError):
                cli.validate_policy(tool, value)
        for tool in TOOLS:
            self.assertEqual(catalog.adoption_policy(tool), POLICY)
            self.assertIn(b"cli_maintenance.py", catalog.maintenance_program(tool))
            self.assertNotIn(b"cli_maintenance.py", catalog.managed_program(tool, POLICY, root=False))
            with self.assertRaises(ValueError):
                cli.handle(tool, POLICY, {"tool": "other", "action": "probe"})

    def test_adopt_preserves_original_and_allows_update_rollback(self):
        for tool in TOOLS:
            with self.subTest(tool=tool):
                slot, entry, relative, task = self.source(tool)
                original = root.identity(entry)
                self.assertEqual(cli.handle(tool, POLICY, task)["status"], "succeeded")
                for action in adapter.WRITES:
                    with self.assertRaises(ValueError):
                        self.apply(tool, action, "v2.0.0")
                self.assertTrue(entry.is_file())
                root.apply(tool, POLICY, task, recipe(tool, "v2.0.0"))
                self.assertEqual(entry.resolve(), slot / relative)
                inventory = cli.observe(tool, POLICY)
                self.assertEqual(inventory["management"]["state"], "managed")
                self.assertEqual(inventory["capabilities"], ["probe", adoption.CHECK, "update", "rollback"])
                self.assertEqual(inventory["installedVersion"], "v2.0.0")
                backup = entry.parent / ".pto-backups" / (entry.name + "-" + task["adoption"]["digest"] + "-" + task["taskId"])
                self.assertEqual(backup.parent.stat().st_mode & 0o777, 0o700)
                self.assertEqual(root.identity(backup), original)
                self.assertEqual(rpm.file_digest(backup), task["adoption"]["digest"])
                self.apply(tool, "update", "v3.0.0")
                self.apply(tool, "rollback", "v1.0.0")
                self.assertEqual(version(tool, entry), "v1.0.0")
                self.assertEqual(root.identity(backup), original)

    def test_install_and_legacy_relative_links(self):
        for tool in TOOLS:
            slot, entry, relative = adapter.paths(tool, self.prefix)
            task = dict(tool=tool, action="install", taskId="a" * 64, targetVersion="v2.0.0")
            res = cli.handle(tool, POLICY, task)
            self.assertEqual(res["phases"]["preflight"]["state"], "succeeded")
            self.apply(tool, "install", "v2.0.0")
            entry.unlink()
            entry.symlink_to(os.path.relpath(slot / relative, entry.parent))
            self.assertEqual(cli.observe(tool, POLICY)["management"]["state"], "managed")
            self.apply(tool, "update", "v2.1.0")
            self.apply(tool, "install", "v2.1.0")
            self.assertEqual(version(tool, entry), "v2.1.0")
            with self.assertRaisesRegex(ValueError, "回退"):
                self.apply(tool, "update", "v2.0.0")

    def test_retry_keeps_the_original_link_on_success_and_failed_verification(self):
        for tool in TOOLS:
            with self.subTest(tool=tool):
                slot, entry, relative = adapter.paths(tool, self.prefix)
                entry.parent.mkdir(exist_ok=True)
                target = slot / relative
                entry.symlink_to(os.path.relpath(target, entry.parent) if tool == TOOLS[0] else target)
                original = root.identity(entry)
                self.assertEqual(cli.observe(tool, POLICY),
                                 {"presence": "absent", "capabilities": ["probe", "install"]})

                def fail_readback(name, path):
                    if path == entry:
                        raise ValueError("readback failed")
                    return version(name, path)

                with patch.object(adapter, "observed_version", side_effect=fail_readback):
                    with self.assertRaisesRegex(ValueError, "切换后"):
                        self.apply(tool, "install", "v1.0.0")
                self.assertFalse(adapter.exists(slot))
                self.assertEqual(root.identity(entry), original)
                self.apply(tool, "install", "v1.0.0")
                self.assertEqual(root.identity(entry), original)
                self.assertEqual(version(tool, entry), "v1.0.0")

    def test_retry_rejects_foreign_links_residual_slots_and_concurrent_changes(self):
        tool = TOOLS[1]
        slot, entry, relative = adapter.paths(tool, self.prefix)
        entry.parent.mkdir()
        entry.symlink_to(slot / relative)
        self.foreign.add(entry)
        with self.assertRaisesRegex(ValueError, "链接"):
            self.apply(tool, "install", "v1.0.0")
        self.foreign.clear()
        with patch.object(rpm, "command", return_value=subprocess.CompletedProcess([], 0, "package", "")):
            with self.assertRaisesRegex(ValueError, "系统软件包"):
                self.apply(tool, "install", "v1.0.0")
        slot.mkdir()
        with self.assertRaises(ValueError):
            self.apply(tool, "install", "v1.0.0")
        slot.rmdir()
        entry.unlink()
        entry.symlink_to(entry.parent / "extra/.." / os.path.relpath(slot / relative, entry.parent))
        with self.assertRaisesRegex(ValueError, "非标准"):
            self.apply(tool, "install", "v1.0.0")
        self.download.assert_not_called()
        entry.unlink()
        entry.symlink_to(slot / relative)

        def replace(*args):
            build(*args)
            replacement = entry.with_suffix(".new")
            replacement.symlink_to(slot / relative)
            replacement.replace(entry)

        self.download.side_effect = replace
        with self.assertRaisesRegex(ValueError, "原安装已变化"):
            self.apply(tool, "install", "v1.0.0")
        self.assertTrue(entry.is_symlink())
        self.assertFalse(adapter.exists(slot))

    def test_tampering_and_downgrade(self):
        tool = TOOLS[0]
        slot, entry, _, task = self.source(tool)
        for invalid in (dict(task, adoption=None), dict(task, params={"path": "/tmp"}),
                        dict(task, tool="other"), dict(task, action="update"),
                        dict(task, taskId="../not-an-id"), dict(task, targetVersion="v0.9.9"),
                        dict(task, adoption=dict(task["adoption"], digest="0" * 64))):
            with self.assertRaises(ValueError):
                root.apply(tool, POLICY, invalid, recipe(tool, invalid["targetVersion"]))
        self.download.assert_not_called()
        self.assertFalse(slot.exists())
        self.assertFalse(entry.is_symlink())

    def test_changed_during_download_is_preserved(self):
        tool = TOOLS[1]
        slot, entry, _, task = self.source(tool)

        def replace(*args):
            build(*args)
            program(entry, "v1.0.1")

        self.download.side_effect = replace
        with self.assertRaisesRegex(ValueError, "原安装已变化"):
            root.apply(tool, POLICY, task, recipe(tool, "v2.0.0"))
        self.assertEqual(version(tool, entry), "v1.0.1")
        self.assertFalse(slot.exists())

    def test_dpkg_host_with_auxiliary_rpm(self):
        cli.DPKG_STATUS.write_text("Package: dpkg\n")
        (self.system / "dpkg-query").touch()
        cli.RPM_DATABASES[0].mkdir()
        for tool in TOOLS:
            _, _, _, task = self.source(tool)
            root.apply(tool, POLICY, task, recipe(tool, "v2.0.0"))
            self.assertEqual(cli.observe(tool, POLICY)["management"]["state"], "managed")
        self.assertTrue(self.query.called)
        for call in self.query.call_args_list:
            self.assertEqual(call.args[:2], (str(self.system / "dpkg-query"), "-S"))

    def test_dpkg_requires_unambiguous_ownership(self):
        entry = self.prefix / "bin/agy"
        cli.DPKG_STATUS.write_text("Package: dpkg\n")
        with self.assertRaisesRegex(ValueError, "无法核实"):
            cli.unmanaged_by_system(entry, required=False)
        (self.system / "dpkg-query").touch()
        for db in cli.RPM_DATABASES:
            db.mkdir()
            (db / "rpmdb.sqlite").touch()
            with self.assertRaisesRegex(ValueError, "系统 RPM"):
                cli.unmanaged_by_system(entry)
            (db / "rpmdb.sqlite").unlink()
        self.query.assert_not_called()
        self.query.side_effect = None
        self.query.return_value = subprocess.CompletedProcess([], 0, "package", "")
        with self.assertRaisesRegex(ValueError, "系统软件包"):
            cli.unmanaged_by_system(entry)
        self.query.return_value = subprocess.CompletedProcess([], 1, "", "error reading status")
        with self.assertRaisesRegex(ValueError, "无法确认"):
            cli.unmanaged_by_system(entry)
        with patch.object(Path, "iterdir", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                cli.unmanaged_by_system(entry)

    def test_untrusted_ambiguous_or_system_owned(self):
        tool = TOOLS[1]
        slot, entry, _, task = self.source(tool)
        self.foreign.add(entry.parent)

        def blocked(reason):
            result = cli.handle(tool, POLICY, {"tool": tool, "action": "probe"})
            self.assertEqual(result["status"], "succeeded")
            inv = result["data"]
            self.assertEqual(inv["management"]["state"], "blocked")
            self.assertIn(reason, inv["management"]["reason"])
            self.assertNotIn(adoption.ADOPT, inv["capabilities"])
            self.assertNotIn("update", inv["capabilities"])

        blocked(str(entry.parent))
        self.foreign.clear()
        entry.chmod(0o775)
        blocked("权限")
        entry.chmod(0o755)
        other = self.system / entry.name
        program(other, "v1.2.0")
        blocked("多个入口")
        other.unlink()
        (self.system / "dpkg-query").touch()
        self.assertEqual(cli.observe(tool, POLICY)["management"]["state"], "migrate")
        self.query.side_effect = None
        self.query.return_value = subprocess.CompletedProcess([], 0, "package", "")
        blocked("系统软件包")
        self.query.return_value = subprocess.CompletedProcess([], 1, "", "cannot open package database")
        blocked("无法确认")
        for manager in ("rpm", "dpkg-query"):
            (self.system / manager).unlink()
        blocked("缺少")
        entry.write_text("#!/bin/sh\n")
        blocked("二进制")
        entry.unlink()
        entry.symlink_to("../home/user/agy")
        blocked("链接")
        entry.unlink()
        slot.mkdir(parents=True)
        blocked("缺少命令入口")
        with self.assertRaises(ValueError):
            root.apply(tool, POLICY, task, recipe(tool, "v2.0.0"))
        self.download.assert_not_called()

    def test_failed_verification_restores_standalone_managed_and_missing(self):
        tool = TOOLS[0]
        slot, entry, _, task = self.source(tool)
        original = root.identity(entry)

        def bad_active(name, path):
            if path == entry and path.is_symlink() and version(name, path) == "v2.0.0":
                raise ValueError("readback mismatch")
            return version(name, path)

        with patch.object(adapter, "observed_version", side_effect=bad_active):
            with self.assertRaisesRegex(ValueError, "切换后"):
                root.apply(tool, POLICY, task, recipe(tool, "v2.0.0"))
            self.assertEqual(root.identity(entry), original)
            self.assertFalse(slot.exists())
            self.assertEqual(list((entry.parent / ".pto-backups").iterdir()), [])
            entry.unlink()
            with self.assertRaisesRegex(ValueError, "切换后"):
                self.apply(tool, "install", "v2.0.0")
            self.assertFalse(adapter.exists(entry))
            self.assertFalse(slot.exists())
            self.apply(tool, "install", "v1.0.0")
            with self.assertRaisesRegex(ValueError, "切换后"):
                self.apply(tool, "update", "v2.0.0")
            self.assertEqual(version(tool, entry), "v1.0.0")

    def test_concurrent_entry_change_is_not_overwritten_on_failure(self):
        tool = TOOLS[0]
        slot, entry, _, task = self.source(tool)

        def replace(name, path):
            if path == entry and path.is_symlink():
                path.unlink()
                program(path, "v4.0.0")
                raise ValueError("concurrent install")
            return version(name, path)

        with patch.object(adapter, "observed_version", side_effect=replace):
            with self.assertRaises(root.RecoveryNeeded):
                root.apply(tool, POLICY, task, recipe(tool, "v2.0.0"))
        self.assertEqual(version(tool, entry), "v4.0.0")
        self.assertTrue(slot.exists())
        backup, = (entry.parent / ".pto-backups").iterdir()
        self.assertEqual(version(tool, backup), "v1.0.0")

    def test_busy_refuses_before_download_and_backup(self):
        tool = TOOLS[1]
        slot, entry, _, task = self.source(tool)
        with patch.object(root, "block_launches", side_effect=adoption.Busy("busy")):
            with self.assertRaises(adoption.Busy):
                root.apply(tool, POLICY, task, recipe(tool, "v2.0.0"))
        self.download.assert_not_called()
        self.assertFalse(slot.exists())
        self.assertFalse((entry.parent / ".pto-backups").exists())

    def test_signed_receipt_for_unmanaged_update_and_busy_adoption(self):
        tool = TOOLS[1]
        slot, entry, _, task = self.source(tool)
        task["requiresExecutor"] = True
        request = self.prefix.parent / task["taskId"]
        request.mkdir()
        (request / "payload").write_text(json.dumps(recipe(tool, task["targetVersion"])))

        def run(body, code, status, detail):
            (request / "task.json").write_text(json.dumps(body))
            with patch.object(Path, "cwd", return_value=request), self.assertRaises(SystemExit) as exit:
                root.run_signed(tool, POLICY)
            self.assertEqual(exit.exception.code, code)
            receipt = json.loads((request / "result.json").read_text())
            self.assertEqual(receipt["status"], status)
            self.assertIn(detail, receipt["summary"])
            (request / "result.json").unlink()

        update = dict(task, action="update")
        del update["adoption"]
        run(update, 1, "failed", "接管已有的独立程序")
        with patch.object(root, "block_launches", side_effect=adoption.Busy("正在使用")):
            run(task, 75, "waiting-idle", "正在使用")
        self.foreign.add(entry.parent)
        run(task, 1, "failed", str(entry.parent))
        self.assertFalse(slot.exists())

    def test_system_owned_and_ambiguous_metadata_stay_read_only(self):
        tool = TOOLS[0]
        slot, entry, _ = adapter.paths(tool, self.prefix)
        system = self.system / entry.name
        program(system, "v1.0.0")
        inv = cli.observe(tool, POLICY)
        self.assertEqual(inv["installedVersion"], "v1.0.0")
        self.assertEqual(inv["management"]["state"], "blocked")
        system.unlink()
        self.apply(tool, "install", "v1.0.0")
        self.query.side_effect = lambda cmd, flag, path: (
            subprocess.CompletedProcess([], 0, "system package", "") if path.endswith("package.json")
            else self.no_owner(cmd, flag, path))
        with self.assertRaisesRegex(ValueError, "系统软件包"):
            self.apply(tool, "update", "v2.0.0")
        self.query.side_effect = self.no_owner
        (slot / "package.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "安装记录"):
            self.apply(tool, "update", "v2.0.0")
        self.assertEqual(version(tool, entry), "v1.0.0")
