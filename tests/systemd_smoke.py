"""Run a genuine Center/Agent/executor round trip on a disposable Actions VM."""
import argparse
import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import catalog
from adapter import TOOLS, WRITES, platform_key

UNITS = Path("/etc/systemd/system")
HOME = Path("/home/pypto-tools/pto-agent")
NODE = "external-smoke"
REPO = "pypto-tools/pto-external-tools"
HOST = "127.0.0.1"


def run(*args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


class Center:
    def __init__(self, cli, work):
        self.cli, self.state = cli, work / "center"
        self.keys = work / "platform-keys"
        run(cli, "keygen", "--dir", self.keys)
        run(cli, "init", "--state", self.state, "--trust", self.keys / "release.pub")
        cert, key = work / "ca.pem", work / "ca.key"
        run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
            "-keyout", key, "-out", cert, stderr=subprocess.DEVNULL)
        self.cert = cert
        self.tls = ssl.create_default_context(cafile=cert)
        token = (self.state / "admin.token").read_text().strip()
        self.auth = base64.b64encode(("admin:" + token).encode()).decode()
        self.process = subprocess.Popen([cli, "serve", "--local", "--state", self.state,
                                         "--admin", HOST + ":18180", "--nodes", HOST + ":18181",
                                         "--cert", cert, "--key", key])

    def api(self, path, body=None):
        raw = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request("https://" + HOST + ":18180/api/" + path, data=raw,
                                     headers={"Authorization": "Basic " + self.auth, "X-PTO-Request": "1",
                                              "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, context=self.tls, timeout=10) as res:
                return json.load(res)
        except urllib.error.HTTPError as err:
            raise RuntimeError(f"{path} {err.code}: {err.read(4096).decode()}") from err

    def until(self, find, label, timeout=360):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise RuntimeError("test Center exited")
            try:
                result = find(self.api("state"))
                if result:
                    return result
            except urllib.error.URLError:
                pass
            time.sleep(1)
        raise TimeoutError(label)

    def action(self, tool, digest, action, want):
        plan = self.api("preview", {"bundle": digest, "action": action, "nodes": [NODE]})
        task = self.api("publish", {"id": plan["id"]})["tasks"][0]["taskId"]
        receipt = self.until(lambda s: next((t for t in s["tasks"] if t["taskId"] == task and
                                  t["state"] not in ("queued", "dispatched", "running")), None), action)
        if receipt["state"] != want:
            raise ValueError(f"{tool} {action}: {receipt}")
        if action == "install" and want == "succeeded":
            phases = receipt["result"]["phases"]
            if any(phases[k]["state"] != "succeeded" for k in ("preflight", "install", "verify")):
                raise ValueError(f"incomplete install receipt: {phases}")
        print(tool, action, receipt["targetVersion"], receipt["state"], flush=True)


def node_fixture(center, platform, tool):
    if HOME.exists() or (UNITS / "pto-agent.service").exists():
        raise RuntimeError("the disposable runner already has a pto-agent")
    # These runner image directories may grant its interactive runner account write access.
    for path in ("/opt", "/usr/local", "/usr/local/bin", "/usr/local/lib", "/usr/local/libexec",
                 "/usr/local/lib/node_modules", "/usr/local/lib/pto-external-tools", "/etc/systemd/system"):
        d = Path(path)
        d.mkdir(exist_ok=True)
        os.chown(d, 0, 0)
        d.chmod(0o755)
    namespace = Path("/var/lib/pto-external-smoke")
    namespace.mkdir(mode=0o755)
    for name in ("bin", "modules", "native"):
        (namespace / name).mkdir(mode=0o755)
    if tool == "codex-cli":
        node_bin = shutil.which("node")
        if node_bin is None:
            raise ValueError("Codex requires Node.js")
        shutil.copyfile(Path(node_bin).resolve(), namespace / "bin/node")
        (namespace / "bin/node").chmod(0o755)
    if any(UNITS.glob("pto-maint-*@.service")):
        raise RuntimeError("the signed-action fixture requires a node with no preinstalled maintenance units")
    for name in ("pto-agent.service", "pto-executor.service"):
        drop = UNITS / (name + ".d")
        drop.mkdir()
        (drop / "fixture.conf").write_text(
            f"[Service]\nBindPaths={namespace}/bin:/usr/local/bin {namespace}/modules:/usr/local/lib/node_modules {namespace}/native:/usr/local/lib/pto-external-tools\n"
            + ("PrivateTmp=yes\n" if name == "pto-agent.service" else ""))
    # Use the same installer entry point, permission checks and enrollment as a new host.
    assets = {"__main__.py": (platform / "deploy/install-agent.py").read_bytes(),
              "release.pub": (center.keys / "release.pub").read_bytes(), "center-ca.pem": center.cert.read_bytes(),
              "executor-units.json": b"{}"}
    arch = {"linux-x64": "amd64", "linux-arm64": "arm64"}[platform_key()]
    for binary in ("pto-agent", "pto-executor"):
        assets[binary + "-" + arch] = (platform / "bin" / binary).read_bytes()
    for name in ("pto-agent.service", "pto-executor.service", "pto-executor.socket", "pto-managed@.service",
                 "pto-executor-update.service", "pto-executor-update.socket", "pto-executor-update.path"):
        assets[name] = (platform / "deploy" / name).read_bytes()
    assets["80-pto-update-proxy.conf"] = (platform / "deploy/pto-maint-.service.d/80-pto-update-proxy.conf").read_bytes()
    version = subprocess.check_output([platform / "bin/pto-executor", "--version"], text=True).strip()
    assets["profile.json"] = json.dumps({"version": version, "center": "https://127.0.0.1:18181",
        "sha256": {k: hashlib.sha256(v).hexdigest() for k, v in assets.items()}}).encode()
    with tempfile.TemporaryDirectory() as tmp:
        installer, invite = Path(tmp) / "install.pyz", Path(tmp) / "invite"
        with zipfile.ZipFile(installer, "w") as archive:
            for name, raw in assets.items():
                archive.writestr(name, raw)
        with invite.open("wb") as f:
            run(center.cli, "invite", "--state", center.state, "--node", NODE, "--group", "CI", stdout=f)
        invite.chmod(0o600)
        run("/usr/bin/python3", installer, "--node", NODE, "--invite-file", invite)
    center.until(lambda s: any(o["tool"] == "pto-agent" and o.get("signedMaintenance") for o in s["inventory"]), "signed maintenance support")
    return namespace


def exercise_local_adoption(center, namespace, tool, digest):
    # Use the verified first install to model an existing standalone CLI.
    # All paths below belong to this VM's private bind-mount fixture.
    package, command, binary = TOOLS[tool]
    slot = namespace / ("modules" if tool == "claude-code" else "native") / package
    entry = namespace / "bin" / command
    if not entry.is_symlink():
        raise ValueError("expected an installed CLI link in the private fixture")
    original = namespace / "original"
    slot.rename(original)
    os.replace(original / binary, entry)
    original_inode = entry.stat().st_ino
    center.action(tool, digest, "custom.adopt-check", "succeeded")
    center.until(lambda s: any(o["tool"] == tool and o.get("management", {}).get("state") == "migrate"
                               for o in s["inventory"]), "standalone CLI detection", 30)
    center.api("executor-grants", {"action": "custom.adopt", "bundle": digest, "groups": ["CI"], "expectedGroups": []})
    center.action(tool, digest, "custom.adopt", "succeeded")
    backup, = (entry.parent / ".pto-backups").iterdir()
    if not entry.is_symlink() or backup.stat().st_ino != original_inode:
        raise ValueError("CLI switch did not preserve the original executable")
    center.until(lambda s: any(o["tool"] == tool and o.get("management", {}).get("state") == "managed"
                               for o in s["inventory"]), "managed CLI detection", 30)


@contextmanager
def clean_system_entry(tool):
    # The disposable Ubuntu images can ship a distro-owned tmux or fish.
    # Restore it even when the lifecycle test fails.
    entry = Path("/usr/bin") / TOOLS[tool][1]
    if not os.path.lexists(entry):
        yield
        return
    with tempfile.TemporaryDirectory(dir=entry.parent) as work:
        saved = Path(work) / entry.name
        entry.rename(saved)
        try:
            yield
        finally:
            saved.rename(entry)


def exercise(args):
    # Match the installer for both the generated CA file and the Agent config.
    os.umask(0o022)
    tool = args.tool
    recipes = catalog.load(args.plans / (tool + ".json"))
    program = catalog.maintenance_program(tool)
    program_digest = hashlib.sha256(program).hexdigest()
    packages = catalog.planned_versions(args.plans, tool, recipes, program_digest)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        center = Center(args.platform / "bin/pto-center", work)
        try:
            center.until(lambda s: True, "startup", 30)
            keys = work / "test-tool-key"
            run(center.cli, "keygen", "--dir", keys)
            public = keys / "release.pub"
            center.api("tool-publisher", {"repository": REPO, "tool": tool, "publicKey": public.read_text().strip(),
                                          "repositoryKey": True})
            namespace = node_fixture(center, args.platform, tool)
            versions = []
            for recipe in recipes:
                bundle = work / (packages[recipe["version"]] + ".json")
                catalog.pack(center.cli, keys / "signing.key", public, bundle, recipe, tool, program)
                registered = center.api("register", catalog.load(bundle))
                if registered["maintenanceDigest"] != program_digest:
                    raise ValueError("Center registered a different maintenance program")
                versions.append(registered["digest"])
                if len(versions) == 1:
                    center.api("maintenance-grants", {"bundle": versions[0],
                               "maintenanceDigest": registered["maintenanceDigest"],
                               "expectedGroups": [], "groups": ["CI"]})
            for action in WRITES:
                center.api("executor-grants", {"action": action, "bundle": versions[0], "groups": ["CI"], "expectedGroups": []})
            center.action(tool, versions[0], "probe", "succeeded")
            def observed(presence, version=""):
                center.until(lambda s: any(o["tool"] == tool and o["node"] == NODE and
                    o["presence"] == presence and o.get("installedVersion", "") == o.get("runningVersion", "") == version
                    for o in s["inventory"]), f"{tool} inventory: {presence} {version}", 20)
            observed("absent")
            center.action(tool, versions[0], "install", "succeeded")
            observed("present", recipes[0]["version"])
            if tool in ("claude-code", "antigravity"):
                exercise_local_adoption(center, namespace, tool, versions[0])
                observed("present", recipes[0]["version"])
            if len(versions) > 1:
                center.action(tool, versions[-1], "update", "succeeded")
                observed("present", recipes[-1]["version"])
                center.action(tool, versions[0], "rollback", "succeeded")
                observed("present", recipes[0]["version"])
            center.action(tool, versions[0], "install", "skipped")
            center.action(tool, versions[0], "probe", "succeeded")
        finally:
            if sys.exc_info()[0]:
                subprocess.run(["journalctl", "--no-pager", "-n", "65", "-u", "pto-agent.service",
                                "-u", "pto-executor.service", "-u", f"pto-maint-{tool}-*"], check=False)
            subprocess.run(["systemctl", "stop", "pto-agent.service", "pto-executor.socket", "pto-executor.service"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            center.process.terminate()
            center.process.wait(timeout=20)


if __name__ == "__main__":
    if os.environ.get("PTO_DISPOSABLE_ACTIONS_VM") != "1" or os.geteuid() != 0:
        sys.exit("requires an explicitly selected disposable GitHub Actions VM")
    parser = argparse.ArgumentParser()
    parser.add_argument("platform", type=Path)
    parser.add_argument("plans", type=Path)
    parser.add_argument("tool", choices=TOOLS)
    args = parser.parse_args()
    with clean_system_entry(args.tool):
        exercise(args)
