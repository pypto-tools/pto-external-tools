import base64
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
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
import native
import packages


def digest(raw):
    return "sha512-" + base64.b64encode(hashlib.sha512(raw).digest()).decode()


def recipe(tool, version):
    if tool in adapter.NATIVE_COMMANDS:
        upstream = version[1:]
        if tool == "miniconda":
            upstream += "-0"
        if tool == "tmux":
            upstream = upstream.rsplit(".", 1)[0]
        assets = {}
        for key in native.ARCHES:
            if tool in native.REPOS:
                tag, name = native.github_asset(tool, upstream, key)
                url = f"https://github.com/{native.REPOS[tool]}/releases/download/{tag}/{name}"
            elif tool == "miniconda":
                url = native.ANACONDA + native.miniconda_name(upstream, key)
            else:
                suffix = "linux-x64/cli_linux_x64" if key == "linux-x64" else "linux-arm/cli_linux_arm64"
                url = f"https://storage.googleapis.com/antigravity-public/antigravity-cli/{upstream}-123/{suffix}.tar.gz"
            assets[key] = {"url": url, "digest": "0" * (128 if tool == "antigravity" else 64)}
        return {"format": 2, "tool": tool, "upstream": upstream, "version": version, "assets": assets}
    return {"format": 1, "tool": tool, "version": version,
            "integrity": {k: digest(k.encode()) for k in ("wrapper", *packages.PLATFORMS)}}


def fake_tree(tool, approved, arch, dest):
    package, _, entry = adapter.TOOLS[tool]
    version = approved["version"][1:]
    labels = {"codex-cli": "codex-cli " + version, "claude-code": version + " (Claude Code)",
              "fish": "fish, version " + version, "tmux": "tmux " + version.rsplit(".", 1)[0],
              "antigravity": version, "herdr": "herdr " + version, "miniconda": "conda " + version}
    label = labels[tool]
    program = dest / entry
    program.parent.mkdir(parents=True)
    program.write_text("#!/bin/sh\nprintf '%s\\n' '" + label + "'\n")
    program.chmod(0o755)
    metadata = "package.json" if tool in adapter.NPM_TOOLS else ".pto-package.json"
    (dest / metadata).write_text(json.dumps({"name": package, "version": version}))


class AdapterTest(unittest.TestCase):
    def test_manifest_actions_and_adoption_policy(self):
        for tool in catalog.TOOLS:
            m = catalog.load(ROOT / "tools" / tool / "pto-tool.json")
            self.assertEqual(m["id"], tool)
            self.assertCountEqual(m["capabilities"], ["probe", "update", "install", "rollback"])
            expected = dict.fromkeys(adapter.WRITES, "signed-maintenance")
            if catalog.adoption_policy(tool):
                expected["custom.adopt"] = "signed-maintenance"
                self.assertEqual([(a["id"], a["effect"], a["supportsBatch"]) for a in m["actions"]],
                                 [("custom.adopt-check", "read", True), ("custom.adopt", "change", True)])
            self.assertEqual(m["systemActions"], expected)
            self.assertEqual(m["maintenanceProgram"], "maintenance.pyz")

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

    def test_refresh_scope_and_changed_matrix(self):
        self.assertEqual(set(catalog.selected_tools("schedule", {})), {"codex-cli", "claude-code", "antigravity"})
        self.assertEqual(catalog.selected_tools("workflow_dispatch", {"fish": True, "tmux": True}), ["fish", "tmux"])
        self.assertEqual(catalog.selected_tools("workflow_dispatch", {"all": True}), list(catalog.TOOLS))
        with self.assertRaises(ValueError):
            catalog.selected_tools("workflow_dispatch", {})
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "plans"
            archived = ROOT / "releases/codex-cli/v0.172.0.json"
            current = catalog.stored_recipe(archived)
            snapshot = Path(tmp) / "catalog/codex-cli.json"
            snapshot.parent.mkdir()
            snapshot.write_bytes(archived.read_bytes())
            def latest(tool, target):
                return current if tool == "codex-cli" else recipe("fish", "v1.0.0")
            with patch.object(catalog, "ROOT", Path(tmp)), patch.object(catalog, "maintenance_program", return_value=b"v1"), \
                    patch.object(catalog, "resolve", side_effect=latest) as fetch:
                # A legacy catalog needs a signed-program revision at the same upstream version.
                self.assertEqual(catalog.discover(out, ["codex-cli", "fish"]), ["codex-cli", "fish"])
                self.assertEqual(fetch.call_count, 2)
                migrated = catalog.load(snapshot)
                migrated["release"]["version"] = current["version"] + "+pto.1"
                migrated["release"]["maintenanceProgram"] = base64.b64encode(b"v1").decode()
                snapshot.write_bytes(catalog.dump(migrated))
                history = Path(tmp) / "releases/codex-cli"
                history.mkdir(parents=True)
                (history / (migrated["release"]["version"] + ".json")).write_bytes(snapshot.read_bytes())
                self.assertEqual(catalog.discover(out, ["codex-cli", "fish"]), ["fish"])
                older = ROOT / "releases/codex-cli/v0.171.0.json"
                (history / older.name).write_bytes(older.read_bytes())
                self.assertEqual(catalog.discover(out, ["codex-cli", "fish"]), ["codex-cli", "fish"])
            self.assertEqual(catalog.planned_tools(out), ["codex-cli", "fish"])
            with patch.object(catalog, "ROOT", Path(tmp)), patch.object(catalog, "maintenance_program", return_value=b"v1"), \
                    patch.object(catalog, "resolve", side_effect=latest):
                catalog.discover(out, ["fish"])
            self.assertEqual(catalog.planned_tools(out), ["fish"])

    def test_immutable_revisions_follow_tested_maintenance_bytes(self):
        tool = "fish"
        version = "v1.0.0"
        approved = recipe(tool, version)
        program = catalog.maintenance_program()
        self.assertEqual(program, catalog.maintenance_program())

        # Exercise the publishing/selection logic without the production signing key.
        def sign(args, **kwargs):
            stage = args[args.index("--dir") + 1]
            release = {"version": args[args.index("--version") + 1],
                       "manifest": catalog.load(stage / "pto-tool.json"),
                       "payload": base64.b64encode((stage / "recipe.json").read_bytes()).decode(),
                       "maintenanceProgram": base64.b64encode((stage / "maintenance.pyz").read_bytes()).decode()}
            args[args.index("--out") + 1].write_bytes(catalog.dump({"release": release}))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plans = root / "plans"
            history = root / "releases" / tool
            public = root / "release.pub"

            def discover():
                with patch.object(catalog, "ROOT", root), patch.object(catalog, "resolve", return_value=approved):
                    return catalog.discover(plans, [tool])

            with patch.object(catalog, "maintenance_program", return_value=program) as build, \
                    patch.object(catalog, "check") as verify, patch.object(catalog.subprocess, "run", side_effect=sign):
                self.assertEqual(discover(), [tool])
                catalog.publish("center", "test-key", public, plans, root)
                first = history / (version + "+pto.1.json")
                original = first.read_bytes()
                self.assertEqual(discover(), [])
                catalog.publish("center", None, public, plans, root)
                build.return_value = program + b"changed"
                with self.assertRaisesRegex(ValueError, "differs from the tested"):
                    catalog.publish("center", "test-key", public, plans, root)
                self.assertEqual(discover(), [tool])
                second = history / (version + "+pto.2.json")
                self.assertEqual(catalog.load(plans / "packages.json")["tools"][tool], {version: second.stem})
                catalog.publish("center", "test-key", public, plans, root)
                self.assertEqual(first.read_bytes(), original)
                self.assertEqual((root / "catalog/fish.json").read_bytes(), second.read_bytes())
                self.assertEqual(discover(), [])
                verify.reset_mock()
                catalog.publish("center", None, public, plans, root)
                self.assertEqual([args[2] for args, _ in verify.call_args_list], [first, second])
                verify.side_effect = subprocess.CalledProcessError(1, "verify")
                with self.assertRaises(subprocess.CalledProcessError):
                    catalog.publish("center", None, public, plans, root)
                verify.side_effect = None
                # Moving on to an upstream release must also verify the catalog being replaced.
                current = root / "catalog/fish.json"
                current.write_bytes(second.read_bytes() + b"\n")
                approved = recipe(tool, "v2.0.0")
                self.assertEqual(discover(), [tool])
                with self.assertRaisesRegex(ValueError, "published records differ"):
                    catalog.publish("center", "test-key", public, plans, root)
                current.write_bytes(second.read_bytes())
                approved = recipe(tool, version)
                self.assertEqual(discover(), [])
                # Even a signed historical revision cannot change immutable upstream inputs.
                bad = catalog.load(first)
                bad["release"]["payload"] = base64.b64encode(b"{}").decode()
                first.write_bytes(catalog.dump(bad))
                with self.assertRaisesRegex(ValueError, "immutable registry inputs"):
                    catalog.publish("center", None, public, plans, root)

    def test_numeric_revision_order_and_changed_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            history = Path(tmp)
            code = b"new program"
            digest = hashlib.sha256(code).hexdigest()
            for n in (2, 10):
                version = f"v1.0.0+pto.{n}"
                data = base64.b64encode(code if n == 2 else b"previous program").decode()
                (history / (version + ".json")).write_bytes(catalog.dump(
                    {"release": {"version": version, "maintenanceProgram": data}}))
            self.assertEqual(catalog.select_package(history, "v1.0.0", digest), "v1.0.0+pto.11")
            (history / "v1.0.0+pto.01.json").touch()
            with self.assertRaisesRegex(ValueError, "invalid package revision"):
                catalog.select_package(history, "v1.0.0", digest)

    def test_installer_index_and_versions(self):
        rows = []
        for version in ("26.9.4-0", "26.9.4-1"):
            for key in native.ARCHES:
                name = native.miniconda_name(version, key)
                rows.append(f'<tr><td><a href="{name}">{name}</a></td><td>size</td><td>date</td><td>{"a"*64}</td></tr>')
        with patch.object(native, "read_metadata", return_value="".join(rows).encode()):
            conda = native.resolve("miniconda")
            self.assertEqual(conda["version"], "v26.9.4001")
            self.assertEqual(native.resolve("miniconda", "26.9.4-0")["version"], "v26.9.4000")
        self.assertEqual(adapter.tmux_version("3.7c"), "v3.7.3")
        conda["assets"]["linux-x64"]["url"] = "https://example.org/installer.sh"
        with self.assertRaisesRegex(ValueError, "unexpected"):
            native.validate(conda, "miniconda", conda["version"])

    def test_miniconda_switch_preserves_absolute_prefix_and_envs(self):
        # A batch installer with an embedded prefix exercises the actual download,
        # checksum, install, atomic switch and version probe without a 200 MB fixture.
        installer = b"""set -eu
case "$0" in *.sh) ;; *) exit 1 ;; esac
test "$1" = -b && test "$2" = -p
mkdir -p "$3/bin"
printf '%s\\n' '#!/bin/sh' "test -d '$3/bin' || exit 1" 'echo conda 26.9.4' > "$3/bin/conda"
chmod 755 "$3/bin/conda"
"""
        digest = hashlib.sha256(installer).hexdigest()
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp)
            prefix.chmod(0o755)
            other = prefix / "other"
            def apply(action, upstream):
                target = native.catalog_version("miniconda", upstream)
                assets = {key: {"url": native.ANACONDA + native.miniconda_name(upstream, key), "digest": digest}
                          for key in native.ARCHES}
                plan = {"format": 2, "tool": "miniconda", "version": target, "upstream": upstream, "assets": assets}
                with patch.object(native.urllib.request, "urlopen", return_value=io.BytesIO(installer)):
                    maintenance.apply("miniconda", action, target, plan, prefix, other)
                self.assertEqual(adapter.inspect("miniconda", prefix, other)[0]["runningVersion"], target)
                return (prefix / "bin/conda").resolve().parents[1]
            original = apply("install", "26.9.4-0")
            envs = original / "envs"
            envs.mkdir()
            self.assertNotEqual(apply("update", "26.9.4-1"), original)
            self.assertEqual(apply("rollback", "26.9.4-0"), original)
            self.assertTrue(envs.is_dir())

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
