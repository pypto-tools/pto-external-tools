"""Offline checks. No test is allowed to create a real system transaction."""
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "node"))
sys.path.insert(0, str(ROOT / "scripts"))
import adapter
import adoption
import catalog
import managed_maintenance as root
import netbird
import rpm_provider as rpm


TMUX = catalog.adoption_policy("tmux")
NETBIRD = catalog.adoption_policy("netbird")
OLD = rpm.Package("tmux", "3.3a", "2.oe2303", "aarch64", "a" * 16, "1" * 64)
VENDOR = rpm.Package("netbird", "0.75.0", "1", "aarch64", netbird.SIGNER, "2" * 64)
NEW = replace(VENDOR, version="0.84.1", digest="3" * 64)


def vendor_recipe():
    version = "v" + NEW.version
    return {"format": 3, "tool": "netbird", "version": version, "assets": {
        key: {"url": netbird.asset_url(version, arch), "digest": "a" * 64}
        for key, arch in netbird.ARCHES.items()}}


def plan(tool, observation, version):
    return {"tool": tool, "action": adoption.ADOPT, "targetVersion": version,
            "adoption": dict(observation["management"], version=observation["installedVersion"])}


class PolicyTest(unittest.TestCase):
    def test_policy_is_fixed_in_reproducible_per_tool_programs(self):
        for bad in ({"provider": "binary", "rpm": "migrate"}, dict(TMUX, command="rm"),
                    dict(TMUX, idleProcess="other"), dict(TMUX, provider="dnf"), NETBIRD):
            with self.assertRaises(ValueError):
                adoption.validate_policy("tmux", bad)
        for tool in catalog.TOOLS:
            program = catalog.maintenance_program(tool)
            self.assertEqual(program, catalog.maintenance_program(tool))
            if tool in ("tmux", "netbird", "claude-code", "antigravity"):
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "probe"
                    path.write_bytes(catalog.managed_program(tool, catalog.adoption_policy(tool), root=False))
                    path.chmod(0o700)
                    # A mismatched tool must be rejected before any host query.
                    result = json.loads(subprocess.check_output([path], input=b'{"tool":"other","action":"probe"}'))
                    self.assertEqual(result["status"], "failed")
            else:
                self.assertEqual(program, catalog.maintenance_program())
        self.assertNotEqual(catalog.maintenance_program("tmux"), catalog.maintenance_program("netbird"))

    def test_busy_includes_detached_servers_and_disappearing_pids(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            for i, name in enumerate(("init", "tmux: server", "tmux: client", "tmux", "tmux-helper", None), 1):
                pid = proc / str(i)
                pid.mkdir()
                if name:
                    (pid / "comm").write_text(name + "\n")
            self.assertEqual(adoption.idle_reason("tmux", proc), "tmux 仍有 1 个服务端、1 个客户端、1 个其他进程")
            for i in (3, 4):
                (proc / str(i) / "comm").unlink()
            self.assertIn("1 个服务端、0 个客户端", adoption.idle_reason("tmux", proc))
            (proc / "2/comm").unlink()
            self.assertEqual(adoption.idle_reason("tmux", proc), "")
            with patch.object(Path, "read_bytes", side_effect=PermissionError):
                with self.assertRaises(PermissionError):
                    adoption.idle_reason("tmux", proc)

    def test_archive_identity_signature_and_digest(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(rpm, "SYSTEM_BIN", Path(tmp)), \
                patch.object(rpm, "trusted_file"), patch.object(rpm, "command") as query:
            entry = Path(tmp) / "tmux"
            entry.write_bytes(b"original")
            sha = hashlib.sha256(b"original").hexdigest()
            out = f"tmux|0|3.3a|2.oe2303|{platform.machine()}|RSA/SHA256, Key ID {OLD.signer}|8\n{entry}\t{sha}\n"
            query.return_value = SimpleNamespace(returncode=0, stdout=out)
            package = rpm.package_info("tmux")
            self.assertEqual(package, replace(OLD, arch=platform.machine(), digest=sha))
            entry.write_bytes(b"modified")
            with self.assertRaisesRegex(ValueError, "已被修改"):
                rpm.package_info("tmux")
            for invalid in (out + out, out.replace("|0|", "|1|"), out.replace("Key ID", "missing"),
                            out.replace("|8\n", "|1\n"), out.replace(platform.machine(), "other")):
                query.return_value.stdout = invalid
                with self.assertRaises(ValueError):
                    rpm.package_info("tmux", Path(tmp) / "old.rpm")
            for sig in ("Payload SHA256 digest: OK\n", "Signature, key ID 1234: NOKEY"):
                query.return_value.stdout = sig
                with self.assertRaisesRegex(ValueError, "签名"):
                    rpm.verified_archive("tmux", entry)

    def test_only_reviewed_package_is_excluded(self):
        for original in ("[main]\n", "[main]", "[main]\nexclude=kernel*,fish\n[extra]\nexclude=other\n",
                         "[main]\nexcludepkgs=old\n# comment\n"):
            changed = rpm.dnf_exclusion(original, "tmux")
            self.assertEqual(changed, rpm.dnf_exclusion(changed, "tmux"))
            self.assertIn("tmux", changed)
            if "kernel" in original:
                self.assertEqual(changed, original.replace("kernel*,fish", "kernel*,fish tmux"))
        for bad in ("[test]\n", "[main]\nexclude=a\nexcludepkgs=b\n", "[main]\nexclude=a\n  b\n", "[main]\n[main]\n"):
            with self.assertRaises(ValueError):
                rpm.dnf_exclusion(bad, "tmux")

    def test_dnf_preserves_quoted_lists_and_rejects_ambiguous_whitespace(self):
        for quote in ("'", '"'):
            start = f"[main]\r\nexcludepkgs = {quote}kernel*, fish{quote}  \r\n"
            changed = rpm.dnf_exclusion(start, "netbird")
            self.assertEqual(changed, start.replace("fish", "fish netbird"))
            self.assertEqual(rpm.dnf_exclusion(changed, "netbird"), changed)
            self.assertEqual(rpm.dnf_exclusion(start, "fish"), start)
        for value in ("kernel*\tnetbird", "kernel*\u00a0netbird", '"kernel*" tmux', "'kernel*", 'kernel*"'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                rpm.dnf_exclusion("[main]\nexclude=" + value + "\n", "netbird")

    def test_dnf_rejects_continuations_and_unrecognized_exclusion_keys(self):
        header = "[main]\nexclude_from_weak=kernel\n"
        for key in ("  excludepkgs", "\texclude", "EXCLUDE", "ExcludePkgs"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                rpm.dnf_exclusion(header + key + "=netbird\n", "netbird")
        with self.assertRaises(ValueError):
            rpm.dnf_exclusion("[Main]\nexcludepkgs=netbird\n", "netbird")
        for key in ("exclude", "excludepkgs"):
            config = header + key + "=netbird\n"
            self.assertEqual(rpm.dnf_exclusion(config, "netbird"), config)

    def test_running_executable_prevents_switch_without_changing_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            executable = Path(tmp) / "tmux"
            shutil.copy2("/usr/bin/sleep", executable)
            digest = rpm.file_digest(executable)
            with subprocess.Popen([executable, "30"]) as user:
                try:
                    with self.assertRaises(adoption.Busy), root.block_launches(executable):
                        self.fail("maintenance proceeded with a running executable")
                    self.assertIsNone(user.poll())
                finally:
                    user.terminate()
            self.assertEqual(rpm.file_digest(executable), digest)
            self.assertTrue(os.access(executable, os.X_OK))

    def test_exact_dnf_transaction_has_no_dependency_side_effects(self):
        b = Mock()
        b.conf = SimpleNamespace()
        b.sack.query.return_value.installed.return_value.filter.return_value = [OLD.identity]
        b.transaction.remove_set, b.transaction.install_set = [OLD.identity, "other"], []
        instance = Mock()
        instance.__enter__ = Mock(return_value=b)
        instance.__exit__ = Mock(return_value=False)
        with patch.dict(sys.modules, {"dnf": SimpleNamespace(Base=lambda: instance)}), \
                patch.object(rpm, "package_info", return_value=OLD):
            before = Mock()
            with self.assertRaisesRegex(ValueError, "未授权"):
                root.transaction("tmux", OLD, None, None, before)
            b.do_transaction.assert_not_called()
            before.assert_not_called()
            b.transaction.remove_set = [OLD.identity]
            before.side_effect = adoption.Busy("still active")
            with self.assertRaises(adoption.Busy):
                root.transaction("tmux", OLD, None, None, before)
            b.do_transaction.assert_not_called()
            root.transaction("tmux", OLD, None, None)
            b.do_transaction.assert_called_once()
            self.assertFalse(b.conf.clean_requirements_on_remove)
            b.fill_sack.assert_called_with(load_system_repo=True, load_available_repos=False)

    def test_vendor_origin_daemon_and_connection(self):
        approved = vendor_recipe()
        netbird.validate(approved, approved["version"])
        approved["assets"]["linux-arm64"]["url"] += "?changed"
        with self.assertRaises(ValueError):
            netbird.validate(approved, approved["version"])
        with self.assertRaises(ValueError):
            netbird.verify_vendor(replace(VENDOR, signer="a" * 16))
        version = "v" + VENDOR.version
        with patch.object(netbird, "active_invocation", return_value="a" * 32) as invocation, \
                patch.object(netbird, "daemon_status", return_value=(version, False)) as status:
            with self.assertRaises(ValueError):
                netbird.wait_ready(version, timeout=0)
            self.assertEqual(netbird.wait_ready(version, False, timeout=0), "a" * 32)
            status.return_value = ("v" + NEW.version, True)
            with self.assertRaises(ValueError):
                netbird.wait_ready(version, timeout=0)
            status.return_value = (version, True)
            invocation.return_value = ""
            with self.assertRaises(ValueError):
                netbird.wait_ready(version, timeout=0)
            invocation.side_effect = ["a" * 32, "b" * 32]
            with self.assertRaises(ValueError):
                netbird.wait_ready(version, timeout=0)

    def test_only_an_active_instance_can_supply_an_invocation_id(self):
        instance = "a" * 32
        state = SimpleNamespace(returncode=0, stdout=f"InvocationID={instance}\nActiveState=active\n")
        with patch.object(netbird, "command", return_value=state) as command:
            self.assertEqual(netbird.active_invocation(), instance)
            command.assert_called_once()
            self.assertIn("ActiveState", command.call_args.args)
            self.assertIn("InvocationID", command.call_args.args)
            state.stdout = f"ActiveState=inactive\nInvocationID={instance}\n"
            self.assertEqual(netbird.active_invocation(), "")
            state.stdout = "ActiveState=active\nInvocationID=partial\n"
            self.assertEqual(netbird.active_invocation(), "")
            state.stdout = f"ActiveState=active\nInvocationID={instance}\n"
            state.returncode = 3
            self.assertEqual(netbird.active_invocation(), "")
