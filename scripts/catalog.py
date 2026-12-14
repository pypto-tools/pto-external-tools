#!/usr/bin/env python3
"""Resolve tested inputs and sign immutable pto-center bundles."""
import argparse
import base64
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "node"))
from adapter import NPM_TOOLS, TOOLS as CLI_TOOLS, WRITES, numbers
import adoption
import cli_adoption
import netbird
import packages as upstream

TOOLS = (*CLI_TOOLS, "netbird")


def resolve(tool, target):
    return netbird.resolve(target) if tool == "netbird" else upstream.resolve(tool, target)


def validate(recipe, tool, version):
    if tool == "netbird":
        netbird.validate(recipe, version)
    else:
        upstream.validate(recipe, tool, version)

FREQUENT = ("codex-cli", "claude-code", "antigravity")
BASELINES = {"codex-cli": "v0.171.0", "claude-code": "v2.1.197"}


def dump(value):
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode()


def load(path):
    return json.loads(path.read_bytes())


def stored_recipe(path):
    return json.loads(base64.b64decode(load(path)["release"]["payload"], validate=True))


def package_revision(software_version, package_version):
    numbers(software_version)
    match = re.fullmatch(re.escape(software_version) + r"\+pto\.([1-9][0-9]*)", package_version)
    if not match:
        raise ValueError(f"invalid package revision for {software_version}: {package_version}")
    return int(match[1])


def history_files(history, version):
    numbers(version)
    legacy = history / (version + ".json")
    revisions = sorted(history.glob(version + "+pto.*.json"), key=lambda p: package_revision(version, p.stem))
    return ([legacy] if legacy.is_file() else []) + revisions


def archived_program_digest(path):
    release = load(path)["release"]
    raw = base64.b64decode(release["maintenanceProgram"], validate=True)
    if not raw or release["version"] != path.stem:
        raise ValueError(f"invalid archived maintenance program: {path}")
    return hashlib.sha256(raw).hexdigest()


def select_package(history, version, program_digest):
    files = history_files(history, version)
    if not files or files[-1].stem == version:
        return version + "+pto.1"
    last = files[-1]
    if archived_program_digest(last) == program_digest:
        return last.stem
    return f"{version}+pto.{package_revision(version, last.stem) + 1}"


def historical_recipe(tool, version):
    history = ROOT / "releases" / tool
    files = history_files(history, version)
    if files:
        recipe = stored_recipe(files[-1])
        validate(recipe, tool, version)
        return recipe
    if tool not in BASELINES:
        raise ValueError(f"missing signed history for {tool} {version}")
    return resolve(tool, version)


def adoption_policy(tool):
    path = ROOT / "tools" / tool / "adoption.json"
    if not path.exists():
        return None
    policy = load(path)
    if isinstance(policy, dict) and policy.get("provider") == "local-cli":
        cli_adoption.validate_policy(tool, policy)
    else:
        adoption.validate_policy(tool, policy)
    return policy


def executable(files, start):
    # Keep the executable reproducible across runner architectures and dates.
    stream = io.BytesIO()
    stream.write(b"#!/usr/bin/python3 -IB\n")
    with zipfile.ZipFile(stream, "w") as archive:
        for name in files:
            archive.writestr(zipfile.ZipInfo(name), (ROOT / "node" / name).read_bytes())
        archive.writestr(zipfile.ZipInfo("__main__.py"), start.encode())
    return stream.getvalue()


def managed_program(tool, policy, *, root):
    files = ["adapter.py", "adoption.py", "rpm_provider.py", "native.py"]
    if tool == "netbird":
        files.append("netbird.py")
    if root:
        files.extend(["packages.py", "maintenance.py", "managed_maintenance.py"])
    module, name = ("managed_maintenance", "run_signed") if root else ("adoption", "main")
    if policy.get("provider") == "local-cli":
        cli_adoption.validate_policy(tool, policy)
        files.append("cli_adoption.py")
        module = "cli_adoption"
        if root:
            files.append("cli_maintenance.py")
            module = "cli_maintenance"
    start = f"from {module} import {name}\n{name}({tool!r}, {dict(sorted(policy.items()))!r})\n"
    return executable(files, start)


def maintenance_program(tool=""):
    # Tools without an adoption policy retain their existing approved bytes.
    policy = adoption_policy(tool) if tool else None
    if policy:
        return managed_program(tool, policy, root=True)
    return executable(("adapter.py", "packages.py", "native.py", "maintenance.py"),
                      "from maintenance import run_signed\nrun_signed()\n")


def selected_tools(event, inputs):
    if event == "schedule":
        return list(FREQUENT)
    if event in ("push", "pull_request") or inputs.get("all") is True:
        return list(TOOLS)
    selected = [tool for tool in TOOLS if inputs.get(tool) is True]
    if not selected:
        raise ValueError("请选择至少一个工具，或勾选刷新全部")
    return selected


def planned_tools(plans):
    tools = load(plans / "packages.json")["tools"]
    if not isinstance(tools, dict) or not tools or any(tool not in TOOLS for tool in tools):
        raise ValueError("empty release plan or unrecognized tool")
    return [tool for tool in TOOLS if tool in tools]


def planned_versions(plans, tool, recipes, program_digest):
    packages = load(plans / "packages.json")
    if packages["maintenanceDigests"][tool] != program_digest:
        raise ValueError("maintenance program differs from the tested release plan")
    versions = packages["tools"][tool]
    if not versions or sorted(versions, key=numbers) != [r["version"] for r in recipes]:
        raise ValueError(f"expected unique, ordered release inputs matching the plan for {tool}")
    for version, package in versions.items():
        package_revision(version, package)
    return versions


def discover(out, tools, target="latest"):
    out.mkdir(parents=True, exist_ok=True)
    changed = []
    digests = {}
    packages = {}
    if target != "latest" and len(tools) != 1:
        raise ValueError("指定版本时请选择一个工具")
    for tool in tools:
        program_digest = hashlib.sha256(maintenance_program(tool)).hexdigest()
        digests[tool] = program_digest
        current = ROOT / "catalog" / (tool + ".json")
        requested = target
        if target != "latest" and tool in NPM_TOOLS:
            requested = "v" + target.removeprefix("v")
        latest = resolve(tool, requested)
        baseline = stored_recipe(current)["version"] if current.exists() else BASELINES.get(tool, latest["version"])
        if numbers(latest["version"]) < numbers(baseline):
            raise ValueError(f"{tool}: upstream latest precedes the current catalog")
        if current.exists() and baseline == latest["version"] and stored_recipe(current) != latest:
            raise ValueError(f"{tool}: upstream changed an already published version")
        if baseline == latest["version"] and current.exists():
            versions = {p.stem.partition("+")[0] for p in (ROOT / "releases" / tool).glob("v*.json")}
            older = [v for v in versions if numbers(v) < numbers(baseline)]
            if older:
                baseline = max(older, key=numbers)
        recipes = {latest["version"]: latest}
        if baseline not in recipes:
            recipes[baseline] = historical_recipe(tool, baseline)
        history = ROOT / "releases" / tool
        packages[tool] = {v: select_package(history, v, program_digest) for v in recipes}
        if (not current.exists() or load(current)["release"]["version"] != packages[tool][latest["version"]]
                or any(not (history / (v + ".json")).is_file() for v in packages[tool].values())):
            changed.append(tool)
        (out / (tool + ".json")).write_bytes(dump([recipes[v] for v in sorted(recipes, key=numbers)]))
        print(tool, ", ".join(packages[tool][v] for v in sorted(recipes, key=numbers)))
    (out / "packages.json").write_bytes(dump({"maintenanceDigests": digests, "tools": packages}))
    (out / "selection.json").write_bytes(dump(tools))
    return changed


def check(cli, public_key, path, tool, version, work):
    validate_identity = load(path)["release"]
    manifest = validate_identity["manifest"]
    if (manifest["id"], manifest["source"]["repository"], validate_identity["version"]) != (
            tool, "pypto-tools/pto-external-tools", version):
        raise ValueError(f"wrong catalog identity: {path}")
    with tempfile.TemporaryDirectory(dir=work) as tmp:
        state = Path(tmp) / "state"
        subprocess.run([cli, "init", "--state", state, "--trust", public_key], check=True)
        subprocess.run([cli, "register", "--state", state, "--file", path], check=True)


def pack(cli, key, public_key, dest, recipe, tool, program, previous_keys=()):
    version = dest.stem
    package_revision(recipe["version"], version)
    validate(recipe, tool, recipe["version"])
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        work = Path(tmp)
        # Every signed revision of this software version must pin the same upstream inputs.
        trusted = [public_key, *previous_keys]
        for path in history_files(dest.parent, recipe["version"]):
            for i, trust in enumerate(trusted):
                try:
                    check(cli, trust, path, tool, path.stem, work)
                    break
                except subprocess.CalledProcessError:
                    if i + 1 == len(trusted):
                        raise
            if stored_recipe(path) != recipe:
                raise ValueError(f"immutable registry inputs changed for {tool} {version}")
        if dest.exists():
            manifest = load(dest)["release"]["manifest"]
            if (archived_program_digest(dest) != hashlib.sha256(program).hexdigest()
                    or manifest.get("softwareVersion") != recipe["version"]
                    or any(manifest.get("systemActions", {}).get(a) != "signed-maintenance" for a in WRITES)):
                raise ValueError(f"existing revision has a different maintenance contract: {tool} {version}")
            return
        if key is None:
            raise ValueError(f"missing signed archive: {tool} {version}")
        stage = work / "tool"
        stage.mkdir()
        manifest = load(ROOT / "tools" / tool / "pto-tool.json")
        manifest["softwareVersion"] = recipe["version"]
        (stage / "pto-tool.json").write_bytes(dump(manifest))
        policy = adoption_policy(tool)
        if policy:
            if manifest["systemActions"].get(adoption.ADOPT) != "signed-maintenance":
                raise ValueError("adoption must use signed maintenance")
            (stage / "adapter.py").write_bytes(managed_program(tool, policy, root=False))
        else:
            shutil.copyfile(ROOT / "node/adapter.py", stage / "adapter.py")
        (stage / "maintenance.pyz").write_bytes(program)
        (stage / "recipe.json").write_bytes(dump(recipe))
        signed = work / "signed.json"
        subprocess.run([cli, "pack", "--dir", stage, "--payload", "recipe.json", "--version", version,
                        "--signing-key", key, "--out", signed], check=True)
        check(cli, public_key, signed, tool, version, work)
        os.link(signed, dest)


def publish(cli, key, public_key, plans, out):
    previous_keys = sorted(public_key.parent.glob("retired-*.pub"))
    for tool in planned_tools(plans):
        program = maintenance_program(tool)
        program_digest = hashlib.sha256(program).hexdigest()
        recipes = load(plans / (tool + ".json"))
        versions = planned_versions(plans, tool, recipes, program_digest)
        current = out / "catalog" / (tool + ".json")
        history_dir = out / "releases" / tool
        latest = recipes[-1]
        if current.exists():
            version = load(current)["release"]["version"]
            current_recipe = stored_recipe(current)
            current_software = current_recipe["version"]
            if numbers(current_software) > numbers(latest["version"]):
                raise ValueError(f"refusing to move {tool} catalog backwards")
            if version != current_software:
                package_revision(current_software, version)
            existing = history_dir / (version + ".json")
            if (existing.read_bytes() != current.read_bytes()
                    or current_software == latest["version"] and current_recipe != latest):
                raise ValueError(f"published records differ for {tool} {version}")
        for recipe in recipes:
            version = versions[recipe["version"]]
            if version != select_package(history_dir, recipe["version"], program_digest):
                raise ValueError(f"package history changed since verification: {tool} {version}")
            history = history_dir / (version + ".json")
            pack(cli, key, public_key, history, recipe, tool, program, previous_keys)
        if current.exists() and current.read_bytes() == history.read_bytes():
            continue
        if key is None:
            raise ValueError(f"catalog differs from verified history: {tool}")
        current.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=current.parent, delete=False) as staging:
            staging.write(history.read_bytes())
        os.replace(staging.name, current)
        current.chmod(0o644)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    find = actions.add_parser("discover")
    find.add_argument("--out", required=True, type=Path)
    find.add_argument("--github-output", type=Path)
    find.add_argument("--tools", nargs="+", choices=TOOLS, default=FREQUENT)
    find.add_argument("--target", default="latest", help="exact upstream version for a single tool")
    find.add_argument("--event", choices=("schedule", "workflow_dispatch", "push", "pull_request"))
    sign = actions.add_parser("publish")
    sign.add_argument("--signing-key", type=Path, help="omit to verify an unchanged catalog")
    for arg in ("cli", "public-key", "plans", "out"):
        sign.add_argument("--" + arg, required=True, type=Path)
    args = parser.parse_args()
    if args.action == "discover":
        inputs = json.loads(os.environ.get("REFRESH_INPUTS", "{}") or "{}")
        tools = selected_tools(args.event, inputs) if args.event else list(dict.fromkeys(args.tools))
        target = (inputs.get("version") or args.target) if args.event == "workflow_dispatch" else args.target
        changed = discover(args.out, tools, target)
        matrix = tools if args.event in ("push", "pull_request") else changed
        if args.github_output:
            with args.github_output.open("a") as output:
                print("changed=" + str(bool(changed)).lower(), file=output)
                print("tools=" + json.dumps(matrix), file=output)
    else:
        key = args.signing_key.resolve() if args.signing_key else None
        publish(args.cli.resolve(), key, args.public_key.resolve(), args.plans, args.out)


if __name__ == "__main__":
    main()
