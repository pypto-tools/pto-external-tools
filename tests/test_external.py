import base64
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "node"))
sys.path.insert(0, str(ROOT / "scripts"))
import adapter
import catalog
import maintenance
import packages


def digest(raw):
    return "sha512-" + base64.b64encode(hashlib.sha512(raw).digest()).decode()


def recipe(tool, version):
    return {"format": 1, "tool": tool, "version": version,
            "integrity": {k: digest(k.encode()) for k in ("wrapper", *packages.PLATFORMS)}}


def fake_tree(tool, approved, arch, dest):
    package, _, entry = adapter.TOOLS[tool]
    version = approved["version"][1:]
    label = "codex-cli " + version if tool == "codex-cli" else version + " (Claude Code)"
    program = dest / entry
    program.parent.mkdir(parents=True)
    program.write_text("#!/bin/sh\nprintf '%s\\n' '" + label + "'\n")
    program.chmod(0o755)
    (dest / "package.json").write_text(json.dumps({"name": package, "version": version}))


class AdapterTest(unittest.TestCase):
    def test_manifests_have_exactly_the_four_actions(self):
        for tool in adapter.TOOLS:
            m = catalog.load(ROOT / "tools" / tool / "pto-tool.json")
            self.assertEqual(m["id"], tool)
            self.assertEqual(m["capabilities"], ["probe", "update", "install", "rollback"])
            self.assertEqual(m["systemActions"], dict.fromkeys(adapter.WRITES, "native-maintenance"))

    def test_direction_and_preflight(self):
        absent = {"presence": "absent"}
        current = {"presence": "present", "installedVersion": "v1.10.0"}
        self.assertEqual(adapter.decision("install", "v1.0.0", absent)[0], "succeeded")
        for action, target, expected in (("update", "v1.9.0", "conflict"), ("rollback", "v1.11.0", "conflict"),
                                          ("update", "v1.10.0", "skipped"), ("rollback", "v1.9.0", "succeeded")):
            self.assertEqual(adapter.decision(action, target, current)[0], expected)
        for v in ("latest", "v2.01.0", "v3.0", "v2.3.0-rc.1", None):
            with self.assertRaises(ValueError):
                adapter.numbers(v)
        with patch.object(adapter, "inspect", return_value=(absent, True)), patch.object(
                adapter, "host_capabilities", return_value=(["install", "probe"], "test")):
            result = adapter.handle({"tool": "codex-cli", "action": "install", "targetVersion": "v1.0.0"})
            self.assertEqual(result["phases"]["preflight"]["state"], "succeeded")
        with patch.object(adapter, "inspect", side_effect=ValueError("unreadable")):
            self.assertEqual(adapter.handle({"tool": "claude-code", "action": "probe"})["data"]["presence"], "unknown")

    def test_switch_and_failed_candidate_preserve_old_install(self):
        for tool in adapter.TOOLS:
            with self.subTest(tool=tool), tempfile.TemporaryDirectory() as tmp, patch.object(
                    maintenance, "materialize", side_effect=fake_tree):
                prefix = Path(tmp)
                prefix.chmod(0o755)
                other = prefix / "other"
                def apply(action, version):
                    maintenance.apply(tool, action, version, recipe(tool, version), prefix, other)
                apply("install", "v1.0.0")
                apply("update", "v2.0.0")
                with patch.object(maintenance, "materialize", side_effect=ValueError("digest failed")):
                    with self.assertRaisesRegex(ValueError, "digest failed"):
                        apply("rollback", "v1.0.0")
                self.assertEqual(adapter.inspect(tool, prefix, other)[0]["installedVersion"], "v2.0.0")
                # Fail only the post-switch read and confirm restoration before exiting.
                observe = adapter.observed_version
                _, entry, _ = adapter.paths(tool, prefix)
                def fail_active(tool_id, path):
                    if path == entry:
                        raise ValueError("post-switch validation")
                    return observe(tool_id, path)
                with patch.object(maintenance, "observed_version", side_effect=fail_active):
                    with self.assertRaisesRegex(ValueError, "post-switch"):
                        apply("rollback", "v1.0.0")
                self.assertEqual(adapter.inspect(tool, prefix, other)[0]["runningVersion"], "v2.0.0")
                apply("rollback", "v1.0.0")
                self.assertEqual(adapter.inspect(tool, prefix, other)[0]["runningVersion"], "v1.0.0")

    def test_foreign_install_is_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp)
            prefix.chmod(0o755)
            other = prefix / "other"
            other.mkdir()
            entry = other / "codex"
            entry.write_text("#!/bin/sh\necho 'codex-cli 1.0.0'\n")
            entry.chmod(0o755)
            info, supported = adapter.inspect("codex-cli", prefix, other)
            self.assertEqual(info["installedVersion"], "v1.0.0")
            self.assertFalse(supported)
            with self.assertRaisesRegex(ValueError, "仅支持盘点"):
                maintenance.apply("codex-cli", "update", "v2.0.0", recipe("codex-cli", "v2.0.0"), prefix, other)

    def test_signed_inputs_and_npm_archives(self):
        r = recipe("codex-cli", "v1.0.0")
        with self.assertRaises(ValueError):
            packages.validate(r, "claude-code", "v1.0.0")
        with self.assertRaises(ValueError):
            packages.integrity("sha512-c2hvcnQ=")
        with tempfile.TemporaryDirectory() as tmp, patch.object(packages, "fetch", return_value=io.BytesIO(b"changed")):
            with self.assertRaisesRegex(ValueError, "SHA-512"):
                packages.download_package("codex-cli", r, "wrapper", Path(tmp) / "package")
        with tempfile.TemporaryDirectory() as tmp:
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tar:
                member = tarfile.TarInfo("package/link")
                member.type = tarfile.SYMTYPE
                member.linkname = "another-file"
                tar.addfile(member)
            buf.seek(0)
            with self.assertRaisesRegex(ValueError, "unsupported"):
                packages.unpack(buf, Path(tmp))


if __name__ == "__main__":
    unittest.main()
