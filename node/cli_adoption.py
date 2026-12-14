"""Read-only checks for centrally installed Claude Code and Antigravity CLIs."""
import json
import os
from pathlib import Path
import stat
import sys

import adapter
import adoption
import rpm_provider as rpm

DPKG_STATUS = Path("/var/lib/dpkg/status")
RPM_DATABASES = (Path("/var/lib/rpm"), Path("/usr/lib/sysimage/rpm"))


def validate_policy(tool, policy):
    if tool not in ("claude-code", "antigravity") or policy != {"provider": "local-cli"}:
        raise ValueError("不支持此工具或本地 CLI 接管策略")


def check_directories(slot, entry):
    # Verify each existing parent before dereferencing any descendant.
    for path in dict.fromkeys([*reversed(entry.parents), *reversed(slot.parents), slot, slot / "bin"]):
        if not adapter.exists(path):
            continue
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError(f"目录须归 root 所有且不可由组或其他用户写入：{path}")


def unmanaged_by_system(entry, *, required=True):
    # Debian's optional rpm utility may consult a private database under HOME.
    # Only skip it when dpkg is usable and there is no system RPM data.
    dpkg = adapter.exists(DPKG_STATUS)
    if dpkg:
        rpm.trusted_file(DPKG_STATUS)
        with DPKG_STATUS.open("rb") as status:
            if not status.read(1):
                raise ValueError("无法核实 dpkg 系统包归属")
        if any(adapter.exists(db) and any(db.iterdir()) for db in RPM_DATABASES):
            raise ValueError("同时检测到 dpkg 和系统 RPM 数据库，无法确认软件包归属")

    # A query failure is not proof of absence. Accept only explicit C-locale
    # "not owned" responses.
    checked = False
    for name, flag, missing in (
        ("rpm", "-qf", f"file {entry} is not owned by any package"),
        ("dpkg-query", "-S", f"dpkg-query: no path found matching pattern {entry}"),
    ):
        cli = rpm.SYSTEM_BIN / name
        if (name == "rpm" and dpkg) or not adapter.exists(cli):
            continue
        result = rpm.command(str(cli), flag, str(entry))
        if result.returncode == 0:
            raise ValueError(f"{entry} 由系统软件包管理，不覆盖系统入口")
        if result.returncode != 1 or (result.stdout + result.stderr).strip() != missing:
            raise ValueError(f"{name} 无法确认 {entry} 的软件包归属")
        checked = True
    if (required or dpkg) and not checked:
        raise ValueError("缺少 rpm 或 dpkg-query，无法核实系统包归属")


def checked_binary(path):
    rpm.trusted_file(path)
    info = path.lstat()
    if info.st_mode & 0o6000 or not info.st_mode & 0o001:
        raise ValueError(f"入口必须是普通用户可执行且没有特殊权限的程序：{path}")
    with path.open("rb") as stream:
        if stream.read(4) != b"\x7fELF":
            raise ValueError(f"仅支持独立的 Linux 二进制文件，请核对启动脚本或链接：{path}")
    return info


def observe(tool, policy):
    validate_policy(tool, policy)
    slot, entry, relative = adapter.paths(tool, adapter.PREFIX)
    system = rpm.SYSTEM_BIN / entry.name
    m = {"state": "blocked"}
    inv = {"presence": "unknown", "capabilities": ["probe"], "management": m}
    try:
        adapter.platform_key()
        check_directories(slot, entry)
        local = adapter.exists(entry)
        other = adapter.exists(system)
        if local or other:
            inv["presence"] = "present"
            m["entry"] = str(entry if local else system)
        if local and other:
            raise ValueError(f"存在多个入口，请核对 {entry} 和 {system} 的安装来源")
        if other:
            if system.is_file() and not system.is_symlink():
                check_directories(slot, system)
                checked_binary(system)
                version = adapter.observed_version(tool, system)
                inv.update(installedVersion=version, runningVersion=version)
            raise ValueError(f"仅盘点系统入口 {system}，接管仅支持 {entry} 的独立程序")
        if not local:
            if adapter.exists(slot):
                raise ValueError(f"缺少命令入口，已有安装目录 {slot}，请先核对")
            return {"presence": "absent", "capabilities": ["probe", "install"]}

        managed = adapter.npm_bin_link(entry, slot, relative)
        if entry.is_symlink() and (not managed or entry.lstat().st_uid != 0):
            raise ValueError(f"入口链接来源不受支持，请核对 {entry} 是否指向 {slot / relative}")
        if managed and not adapter.exists(slot):
            # The legacy installer published this link before the package.
            # Only reuse an exact target, never a path with extra indirection.
            target = slot / relative
            if os.readlink(entry) not in (str(target), os.path.relpath(target, entry.parent)):
                raise ValueError(f"无法复用非标准入口链接：{entry}")
            unmanaged_by_system(entry, required=False)
            return {"presence": "absent", "capabilities": ["probe", "install"]}
        if not managed and adapter.exists(slot):
            raise ValueError(f"独立入口与软件目录 {slot} 同时存在，请先核对")
        binary = slot / relative if managed else entry
        info = checked_binary(binary)
        version = adapter.observed_version(tool, entry)
        inv.update(installedVersion=version, runningVersion=version)
        if managed:
            record = slot / ("package.json" if tool in adapter.NPM_TOOLS else ".pto-package.json")
            rpm.trusted_file(record)
            for path in (entry, binary, record):
                unmanaged_by_system(path, required=False)
            meta = json.loads(record.read_bytes())
            if (not isinstance(meta, dict) or meta.get("name") != adapter.TOOLS[tool][0]
                    or meta.get("version") != version[1:]):
                raise ValueError(f"安装记录与入口版本不符：{record}")
            m.update(state="managed", provider="npm" if tool in adapter.NPM_TOOLS else "PTO")
            inv["capabilities"] = ["probe", adoption.CHECK, "update", "rollback"]
        else:
            unmanaged_by_system(entry)
            digest = rpm.file_digest(entry)
            if entry.lstat().st_ctime_ns != info.st_ctime_ns:
                raise ValueError("盘点期间原入口发生变化，请重新检查")
            m.update(state="migrate", provider="standalone", destination=str(entry), digest=digest,
                     identity=f"{entry.name} {version} ({info.st_dev}:{info.st_ino})",
                     impact=f"原件备份到 {entry.parent}/.pto-backups/，将 {entry} 原子切换为指向 {slot / relative} 的链接。")
            inv["capabilities"] = ["probe", adoption.CHECK, adoption.ADOPT]
        return inv
    except adoption.TRANSIENT_ERRORS as error:
        return adoption.block(inv, str(error)[:300])


def summary(inv):
    if inv.get("management", {}).get("state") == "migrate":
        return "可接管独立程序，核对版本和原入口后再迁移"
    return adoption.check_summary(inv)


def decide(task, inv):
    status, note = adoption.decide(task, inv)
    if inv.get("management", {}).get("state") == "migrate":
        if task["action"] != adoption.ADOPT:
            return "conflict", "请先检查并接管已有的独立程序"
        if status == "succeeded":
            return status, summary(inv)
    return status, note


def handle(tool, policy, task):
    action = task["action"]
    if task["tool"] != tool or action not in ("probe", adoption.CHECK, *adoption.WRITES):
        raise ValueError("工具或动作与本地 CLI 接管策略不匹配")
    inv = observe(tool, policy)
    if action in ("probe", adoption.CHECK):
        blocked = inv.get("management", {}).get("state") == "blocked"
        status = "conflict" if blocked and action == adoption.CHECK else "succeeded"
        return {"status": status, "data": inv, "summary": summary(inv)}
    status, note = decide(task, inv)
    result = {"status": status, "summary": note}
    if action == "install":
        result["phases"] = {"preflight": {"state": status, "summary": note}}
    return result


def main(tool, policy):
    try:
        result = handle(tool, policy, json.load(sys.stdin))
    except adoption.TRANSIENT_ERRORS as error:
        result = {"status": "failed", "summary": str(error)[:300]}
    print(json.dumps(result, ensure_ascii=False))
