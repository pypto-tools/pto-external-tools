"""Check real vendor RPM inputs and the PTO signature without installing a VPN."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import catalog
import adapter
import native
import netbird
import rpm_provider as rpm


def verify_asset(archive, recipe, work):
    key = adapter.platform_key()
    if rpm.file_digest(archive) != recipe["assets"][key]["digest"]:
        raise ValueError("RPM does not match release SHA-256")
    package = rpm.package_info("netbird", archive)
    netbird.verify_vendor(package)
    if "v" + package.version != recipe["version"]:
        raise ValueError("RPM version does not match release")
    # Extract just the named member to stdout. Never execute RPM scripts,
    # install a service, create a network interface or join a network here.
    binary = work / "netbird"
    with binary.open("xb") as output, subprocess.Popen(["rpm2cpio", archive], stdout=subprocess.PIPE) as source:
        subprocess.run(["cpio", "-i", "--to-stdout", "--quiet", "/usr/bin/netbird", "./usr/bin/netbird"],
                       stdin=source.stdout, stdout=output, check=True, timeout=90)
        if source.wait(timeout=10):
            raise ValueError("invalid RPM payload")
    if rpm.file_digest(binary) != package.digest:
        raise ValueError("RPM executable digest mismatch")
    binary.chmod(0o700)
    if netbird.cli_version(binary) != recipe["version"]:
        raise ValueError("unexpected NetBird CLI version")
    print("NetBird RPM verified:", package.identity, flush=True)


def exercise(cli, plans):
    recipes = catalog.load(plans / "netbird.json")
    program = catalog.maintenance_program("netbird")
    packages = catalog.planned_versions(plans, "netbird", recipes, hashlib.sha256(program).hexdigest())
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        keys = root / "test-key"
        subprocess.run([cli, "keygen", "--dir", keys], check=True)
        for recipe in recipes:
            version = recipe["version"]
            work = root / version
            work.mkdir()
            dest = work / (packages[version] + ".json")
            catalog.pack(cli, keys / "signing.key", keys / "release.pub", dest, recipe, "netbird", program)
            release = catalog.load(dest)["release"]
            probe = work / "adapter"
            probe.write_bytes(base64.b64decode(release["adapter"], validate=True))
            probe.chmod(0o700)
            reply = json.loads(subprocess.check_output([probe], input=b'{"tool":"netbird","action":"probe"}', timeout=30))
            if reply["status"] != "succeeded" or reply["data"]["presence"] not in ("present", "absent", "unknown"):
                raise ValueError("invalid probe result")
            archive = work / "netbird.rpm"
            native.download(recipe["assets"][adapter.platform_key()], archive)
            verify_asset(archive, recipe, work)


if __name__ == "__main__":
    args = argparse.ArgumentParser()
    args.add_argument("cli", type=Path)
    args.add_argument("plans", type=Path)
    options = args.parse_args()
    exercise(options.cli.resolve(), options.plans)
