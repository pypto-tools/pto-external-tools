"""Exercise exact upstream packages without touching system installations."""
import argparse
import json
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "node"))
from adapter import TOOLS, inspect
from maintenance import apply


def verify(tool, recipes):
    with tempfile.TemporaryDirectory() as tmp:
        prefix = Path(tmp)
        other = prefix / "other"
        assert inspect(tool, prefix, other) == ({"presence": "absent"}, True)
        steps = [("install", recipes[0])]
        if len(recipes) > 1:
            steps.extend([("update", recipes[-1]), ("rollback", recipes[0])])
        for action, recipe in steps:
            version = recipe["version"]
            apply(tool, action, version, recipe, prefix, other)
            inventory, managed = inspect(tool, prefix, other)
            if not managed or (inventory.get("installedVersion"), inventory.get("runningVersion")) != (version, version):
                raise ValueError(f"{tool} {action} version mismatch: {inventory}")
            print(tool, action, inventory["runningVersion"], flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("plans", type=Path)
    p.add_argument("tool", choices=TOOLS)
    args = p.parse_args()
    verify(args.tool, json.loads((args.plans / (args.tool + ".json")).read_bytes()))
