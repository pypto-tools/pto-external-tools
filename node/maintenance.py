#!/usr/bin/python3
"""Apply a verified external-tool recipe to a root-owned installation."""
import ctypes
import fcntl
import json
import os
import re
import stat
import sys
import tempfile
from pathlib import Path

from adapter import (PREFIX, TOOLS, WRITES, decision, exists, inspect, npm_bin_link,
                     observed_version, paths, platform_key)
from packages import materialize, validate


def directory(path, create=False):
    if create:
        path.mkdir(mode=0o755, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError(f"维护目录的所有者或写权限异常：{path}")


def sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def exchange(a, b):
    # Both directories are on the same Linux filesystem. A running command
    # therefore sees a complete package even during adoption of an npm install.
    libc = ctypes.CDLL(None, use_errno=True)
    fn = libc.renameat2
    fn.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    if fn(-100, os.fsencode(a), -100, os.fsencode(b), 2) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def apply(tool, action, version, recipe, prefix=PREFIX, other_bin=Path("/usr/bin")):
    validate(recipe, tool, version)
    arch = platform_key()
    slot, entry, executable = paths(tool, prefix)
    directory(prefix)
    for d in (entry.parent, prefix / "lib", slot.parent.parent, slot.parent):
        directory(d, create=True)
    scope = slot.parent
    fd = os.open(scope, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        inventory, standard = inspect(tool, prefix, other_bin)
        if not standard:
            raise ValueError("该安装方式仅支持盘点")
        status, note = decision(action, version, inventory)
        if status == "skipped" and inventory.get("runningVersion") == version:
            return
        if status != "succeeded":
            raise ValueError(note)
        present = inventory["presence"] == "present"
        if present:
            directory(slot)
        with tempfile.TemporaryDirectory(prefix=".pto-stage-" + slot.name + "-", dir=scope) as tmp:
            work = Path(tmp)
            work.chmod(0o755)
            staged = work / "package"
            materialize(tool, recipe, arch, staged)
            if observed_version(tool, staged / executable) != version:
                raise ValueError("候选程序与批准版本不同")
            for path, _, _ in os.walk(staged, topdown=False):
                sync_dir(path)
            # An external package manager is outside our flock. Check the
            # observed identity again immediately before publishing the tree.
            if inspect(tool, prefix, other_bin) != (inventory, standard):
                raise ValueError("下载期间本机安装已变化，请重新盘点")
            if present:
                exchange(staged, slot)
            else:
                if not exists(entry):
                    entry.symlink_to(os.path.relpath(slot / executable, entry.parent))
                    sync_dir(entry.parent)
                elif not npm_bin_link(entry, slot, executable):
                    raise ValueError("CLI 入口已被占用")
                os.rename(staged, slot)
            try:
                sync_dir(scope)
                if observed_version(tool, entry) != version:
                    raise ValueError("切换后未读回目标版本")
            except Exception:
                if present:
                    exchange(staged, slot)
                else:
                    os.rename(slot, staged)
                    if npm_bin_link(entry, slot, executable):
                        entry.unlink()
                        sync_dir(entry.parent)
                sync_dir(scope)
                raise
    finally:
        os.close(fd)


def run_request(request, expected=None):
    if os.geteuid() != 0:
        raise ValueError("需要 root 执行器")
    for path in (PREFIX, request):
        for parent in [*reversed(path.parents), path]:
            directory(parent)
    task = json.loads((request / "task.json").read_bytes())
    tool, action, task_id = task.get("tool"), task.get("action"), task.get("taskId")
    if (tool not in TOOLS or action not in WRITES or task_id != request.name
            or not re.fullmatch("[0-9a-f]{64}", request.name) or task.get("requiresExecutor") is not True
            or expected is not None and (tool, action, task_id) != expected):
        raise ValueError("维护程序与已授权任务不一致")
    if task.get("params") or task.get("values"):
        raise ValueError("外部 CLI 维护动作不接受自定义参数")
    recipe = json.loads((request / "payload").read_bytes())
    apply(tool, action, task["targetVersion"], recipe)
    print(f"{tool} {action} {task['targetVersion']} 已核实")


def run_signed():
    run_request(Path.cwd())


def main(args):
    if len(args) != 3 or not re.fullmatch("[0-9a-f]{64}", args[2]):
        raise ValueError("需要执行器指定工具、动作和任务 ID")
    run_request(Path("/var/lib/pto-executor/requests") / args[2], tuple(args))


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (OSError, ValueError, KeyError, AttributeError) as err:
        sys.exit(str(err))
