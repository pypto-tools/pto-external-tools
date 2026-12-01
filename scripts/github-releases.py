"""Attach each immutable signed package to its own tool-version GitHub Release."""
import argparse
import filecmp
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from catalog import load, numbers, planned_tools


def gh(*args, check=True):
    return subprocess.run(["gh", "release", *args, "--repo", "pypto-tools/pto-external-tools"],
                          check=check, capture_output=True, text=True)


def publish(root, plans):
    if os.environ.get("GITHUB_REPOSITORY") != "pypto-tools/pto-external-tools" or os.environ.get("GITHUB_REF") != "refs/heads/main":
        raise ValueError("formal tool releases run only on the repository's main branch")
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    for tool in planned_tools(plans):
        for recipe in load(plans / (tool + ".json")):
            version = recipe["version"]
            numbers(version)
            tag = f"{tool}-{version}"
            asset = tag + ".json"
            source = root / "releases" / tool / (version + ".json")
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / asset
                info = gh("view", tag, "--json", "assets,isDraft,tagName", check=False)
                if info.returncode:
                    shutil.copyfile(source, path)
                    gh("create", tag, path, "--title", f"{tool} {version}", "--notes",
                       f"Signed pto-center bundle for {tool} {version}.", "--target", revision, "--latest=false")
                else:
                    release = json.loads(info.stdout)
                    if release["isDraft"] or release["tagName"] != tag:
                        raise ValueError(f"unexpected release state for {tag}")
                    if asset in [item["name"] for item in release["assets"]]:
                        gh("download", tag, "--pattern", asset, "--dir", tmp)
                        if not filecmp.cmp(path, source, shallow=False):
                            raise ValueError(f"published bytes differ: {tag}")
                    else:
                        shutil.copyfile(source, path)
                        gh("upload", tag, path)
                print(tag, flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("plans", type=Path)
    args = p.parse_args()
    try:
        publish(Path.cwd(), args.plans)
    except subprocess.CalledProcessError as err:
        raise SystemExit(err.stderr or str(err))
