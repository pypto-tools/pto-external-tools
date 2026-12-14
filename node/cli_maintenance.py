"""Signed local CLI changes. The only inputs are the approved task and package."""
import ctypes
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile

import adapter
import adoption
import cli_adoption as cli
import maintenance
from managed_maintenance import RecoveryNeeded, block_launches, ensure_directory
import packages
import rpm_provider as rpm


def move_new(source, destination):
    # Unlike rename(), RENAME_NOREPLACE will not overwrite a newly created
    # empty directory between the last inventory check and the switch.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renameat2(-100, os.fsencode(source), -100, os.fsencode(destination), 1) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def identity(path):
    info = path.lstat()
    return info.st_dev, info.st_ino


def source_identity(slot, entry, relative):
    return tuple(identity(path) if adapter.exists(path) else None
                 for path in (entry, slot, slot / relative))


def switch(tool, policy, task, before, staged, original):
    slot, entry, relative = adapter.paths(tool, adapter.PREFIX)
    version = task["targetVersion"]
    adopting = task["action"] == adoption.ADOPT
    existing = before.get("management", {}).get("state") == "managed"
    reuse_link = task["action"] == "install" and original[0] is not None
    target = slot / relative
    candidate = identity(staged), identity(staged / relative)
    backup = None
    if adopting:
        # Store the original inode (including permissions) on the same mount.
        # A completed exchange leaves the backup and new entry in one step.
        directory = entry.parent / ".pto-backups"
        ensure_directory(directory, 0o700)
        backup = directory / (entry.name + "-" + before["management"]["digest"] + "-" + task["taskId"])
    if cli.observe(tool, policy) != before or source_identity(slot, entry, relative) != original:
        raise ValueError("下载期间原安装已变化，请重新检查")
    installed = linked = prepared = False
    try:
        if existing:
            maintenance.exchange(staged, slot)
            installed = True
            if identity(staged) != original[1] or identity(staged / relative) != original[2]:
                raise ValueError("切换期间原软件目录已变化")
        else:
            move_new(staged, slot)
            installed = True
            maintenance.sync_dir(slot.parent)
            if adopting:
                backup.symlink_to(target)
                prepared = True
                with block_launches(entry):
                    if identity(entry) != original[0] or rpm.file_digest(entry) != before["management"]["digest"]:
                        raise ValueError("接管前原入口已变化")
                    maintenance.exchange(backup, entry)
                    linked = True
                    if identity(backup) != original[0]:
                        raise ValueError("切换期间原入口已变化")
                maintenance.sync_dir(backup.parent)
            elif not reuse_link:
                entry.symlink_to(target)
                linked = True
            maintenance.sync_dir(entry.parent)
        maintenance.sync_dir(slot.parent)
        after = cli.observe(tool, policy)
        if (after.get("management", {}).get("state") != "managed"
                or after.get("installedVersion") != version or after.get("runningVersion") != version
                or (reuse_link and identity(entry) != original[0])
                or (identity(slot), identity(target)) != candidate):
            raise ValueError("切换后未能核实受管入口和目标版本")
    except Exception:
        try:
            if installed:
                if (identity(slot), identity(target)) != candidate:
                    raise RecoveryNeeded("新目录已被其他操作更改")
                with block_launches(target):
                    if linked:
                        if not entry.is_symlink() or os.readlink(entry) != str(target):
                            raise RecoveryNeeded("新入口已被其他操作更改")
                        if adopting:
                            if identity(backup) != original[0] or rpm.file_digest(backup) != before["management"]["digest"]:
                                raise RecoveryNeeded("原入口的备份已变化")
                            maintenance.exchange(backup, entry)
                        else:
                            entry.unlink()
                        maintenance.sync_dir(entry.parent)
                    if existing:
                        maintenance.exchange(staged, slot)
                    else:
                        move_new(slot, staged)
                maintenance.sync_dir(slot.parent)
            if prepared:
                if not backup.is_symlink() or os.readlink(backup) != str(target):
                    raise RecoveryNeeded("临时链接已变化")
                backup.unlink()
                maintenance.sync_dir(backup.parent)
            if installed and (source_identity(slot, entry, relative) != original or cli.observe(tool, policy) != before):
                raise RecoveryNeeded("无法重新核对原安装")
        except Exception as recovery:
            raise RecoveryNeeded(f"恢复未核实，请检查 {entry}、{backup or slot} 和 {staged.parent}") from recovery
        raise


def apply(tool, policy, task, recipe):
    cli.validate_policy(tool, policy)
    action, version = task["action"], task["targetVersion"]
    if (task["tool"] != tool or action not in adoption.WRITES or task.get("params") or task.get("values")
            or not re.fullmatch("[a-f0-9]{64}", task["taskId"])
            or (action == adoption.ADOPT) != (task.get("adoption") is not None)):
        raise ValueError("维护任务与已批准的工具、动作或参数不符")
    packages.validate(recipe, tool, version)
    arch = adapter.platform_key()
    slot, entry, relative = adapter.paths(tool, adapter.PREFIX)
    cli.check_directories(slot, entry)
    maintenance.directory(adapter.PREFIX)
    for directory in dict.fromkeys([entry.parent, adapter.PREFIX / "lib", slot.parent.parent, slot.parent]):
        ensure_directory(directory)
    # Serialize with the original npm/native installer as well as this policy.
    fd = os.open(slot.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        before = cli.observe(tool, policy)
        status, note = cli.decide(task, before)
        if status == "skipped" and before.get("runningVersion") == version:
            return
        if status != "succeeded":
            raise ValueError(note)
        original = source_identity(slot, entry, relative)
        if action == adoption.ADOPT:
            with block_launches(entry):
                pass  # Defer an active CLI before spending time on downloads.
        work = Path(tempfile.mkdtemp(prefix=".pto-stage-" + slot.name + "-", dir=slot.parent))
        preserve = False
        try:
            work.chmod(0o755)
            staged = work / "package"
            packages.materialize(tool, recipe, arch, staged)
            cli.checked_binary(staged / relative)
            if adapter.observed_version(tool, staged / relative) != version:
                raise ValueError("候选程序与签名版本不符")
            for path, _, _ in os.walk(staged, topdown=False):
                maintenance.sync_dir(path)
            switch(tool, policy, task, before, staged, original)
        except RecoveryNeeded:
            preserve = True
            work.chmod(0o700)
            raise
        finally:
            if not preserve:
                shutil.rmtree(work)
    finally:
        os.close(fd)


def run_signed(tool, policy):
    request = Path.cwd()
    if os.geteuid() != 0 or not re.fullmatch("[a-f0-9]{64}", request.name):
        raise ValueError("需要 root 执行器的私有任务目录")
    for path in [*reversed(request.parents), request]:
        maintenance.directory(path)
    task = json.loads((request / "task.json").read_bytes())
    if task.get("taskId") != request.name or task.get("requiresExecutor") is not True:
        raise ValueError("任务身份不匹配")
    try:
        apply(tool, policy, task, json.loads((request / "payload").read_bytes()))
        return
    except adoption.Busy as error:
        status, reason = "waiting-idle", str(error)
    except RecoveryNeeded as error:
        status, reason = "unknown", str(error)
    except ValueError as error:
        status, reason = "failed", str(error)
    except Exception as error:
        status, reason = "failed", "维护步骤失败，请核对系统依赖、代理和执行器日志"
        print(type(error).__name__, file=sys.stderr)
    with (request / "result.json").open("x") as report:
        json.dump({"status": status, "summary": reason[:300]}, report, ensure_ascii=False)
    raise SystemExit(75 if status == "waiting-idle" else 1)
