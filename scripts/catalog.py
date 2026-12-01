#!/usr/bin/env python3
"""Resolve tested inputs and sign immutable pto-center bundles."""
import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "node"))
from adapter import TOOLS, numbers
from packages import resolve, validate

BASELINES = {"codex-cli": "v0.171.0", "claude-code": "v2.1.197"}


def dump(value):
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode()


def load(path):
    return json.loads(path.read_bytes())


def stored_recipe(path):
    return json.loads(base64.b64decode(load(path)["release"]["payload"], validate=True))


def discover(out):
    out.mkdir(parents=True, exist_ok=True)
    changed = False
    for tool in TOOLS:
        current = ROOT / "catalog" / (tool + ".json")
        baseline = load(current)["release"]["version"] if current.exists() else BASELINES[tool]
        latest = resolve(tool)
        if numbers(latest["version"]) < numbers(baseline):
            raise ValueError(f"{tool}: upstream latest precedes the current catalog")
        if current.exists() and baseline == latest["version"] and stored_recipe(current) != latest:
            raise ValueError(f"{tool}: upstream changed an already published version")
        changed |= not current.exists() or baseline != latest["version"]
        if baseline == latest["version"]:
            older = [p.stem for p in (ROOT / "releases" / tool).glob("v*.json") if numbers(p.stem) < numbers(baseline)]
            if older:
                baseline = max(older, key=numbers)
        recipes = {latest["version"]: latest}
        if baseline not in recipes:
            previous = ROOT / "releases" / tool / (baseline + ".json")
            if previous.exists():
                recipes[baseline] = stored_recipe(previous)
                validate(recipes[baseline], tool, baseline)
            else:
                recipes[baseline] = resolve(tool, baseline)
        (out / (tool + ".json")).write_bytes(dump([recipes[v] for v in sorted(recipes, key=numbers)]))
        print(tool, ", ".join(sorted(recipes, key=numbers)))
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


def pack(cli, key, public_key, dest, recipe, tool, previous_keys=()):
    version = recipe["version"]
    validate(recipe, tool, version)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        work = Path(tmp)
        if dest.exists():
            trusted = [public_key, *previous_keys]
            for i, trust in enumerate(trusted):
                try:
                    check(cli, trust, dest, tool, version, work)
                    break
                except subprocess.CalledProcessError:
                    if i + 1 == len(trusted):
                        raise
            if stored_recipe(dest) != recipe:
                raise ValueError(f"immutable registry inputs changed for {tool} {version}")
            return
        stage = work / "tool"
        stage.mkdir()
        shutil.copyfile(ROOT / "tools" / tool / "pto-tool.json", stage / "pto-tool.json")
        shutil.copyfile(ROOT / "node/adapter.py", stage / "adapter.py")
        (stage / "recipe.json").write_bytes(dump(recipe))
        signed = work / "signed.json"
        subprocess.run([cli, "pack", "--dir", stage, "--payload", "recipe.json", "--version", version,
                        "--signing-key", key, "--out", signed], check=True)
        check(cli, public_key, signed, tool, version, work)
        os.link(signed, dest)


def publish(cli, key, public_key, plans, out):
    previous_keys = sorted(public_key.parent.glob("retired-*.pub"))
    for tool in TOOLS:
        recipes = load(plans / (tool + ".json"))
        if not recipes or [r["version"] for r in recipes] != sorted({r["version"] for r in recipes}, key=numbers):
            raise ValueError("expected unique, ordered release inputs")
        current = out / "catalog" / (tool + ".json")
        for recipe in recipes:
            history = out / "releases" / tool / (recipe["version"] + ".json")
            pack(cli, key, public_key, history, recipe, tool, previous_keys)
        if current.exists() and numbers(load(current)["release"]["version"]) > numbers(recipes[-1]["version"]):
            raise ValueError(f"refusing to move {tool} catalog backwards")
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
    sign = actions.add_parser("publish")
    for arg in ("cli", "signing-key", "public-key", "plans", "out"):
        sign.add_argument("--" + arg, required=True, type=Path)
    args = parser.parse_args()
    if args.action == "discover":
        changed = discover(args.out)
        if args.github_output:
            with args.github_output.open("a") as output:
                print("changed=" + str(changed).lower(), file=output)
    else:
        publish(args.cli.resolve(), args.signing_key.resolve(), args.public_key.resolve(), args.plans, args.out)


if __name__ == "__main__":
    main()
