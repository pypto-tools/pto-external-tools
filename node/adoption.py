"""Read-only adapter for tools with a signed system-package adoption policy."""
import json
from pathlib import Path
import stat
import subprocess
import sys

import adapter
import rpm_provider as rpm

CHECK = "custom.adopt-check"
ADOPT = "custom.adopt"
WRITES = (*adapter.WRITES, ADOPT)
TRANSIENT_ERRORS = (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError)


class Busy(Exception):
    """Raised only before any change to the installed tool."""


def validate_policy(tool, policy):
    if (not isinstance(policy, dict) or set(policy) - {"provider", "rpm", "idleProcess"}
            or policy.get("idleProcess", tool) != tool or (tool == "tmux" and "idleProcess" not in policy)):
        raise ValueError("接管策略字段无效")
    if policy.get("provider") == "binary" and policy.get("rpm") == "migrate":
        if tool in adapter.NATIVE_COMMANDS and adapter.NATIVE_COMMANDS[tool] == tool:
            return
    if tool == "netbird" and policy.get("provider") == "dnf" and policy.get("rpm") == "adopt":
        return
    raise ValueError("不支持此安装来源与接管方式的组合")


def idle_reason(process, proc=Path("/proc")):
    if not process:
        return ""
    # Include detached servers and all users. Never run 'tmux ls' against user sockets.
    counts = {"server": 0, "client": 0, "other": 0}
    seen = False
    for pid in proc.iterdir():
        if not pid.name.isdecimal():
            continue
        try:
            name = (pid / "comm").read_bytes().rstrip(b"\n")
            seen = True
        except (FileNotFoundError, ProcessLookupError):
            continue
        if name == process.encode() or name.startswith((process + ":").encode()):
            kind = name.partition(b":")[2].strip()
            if kind in (b"server", b"client"):
                counts[kind.decode()] += 1
            else:
                counts["other"] += 1
    if not seen:
        raise ValueError("无法通过 /proc 核实主机进程，已停止变更")
    if not sum(counts.values()):
        return ""
    if process == "tmux":
        return f"tmux 仍有 {counts['server']} 个服务端、{counts['client']} 个客户端、{counts['other']} 个其他进程"
    return f"{process} 仍有 {sum(counts.values())} 个进程"


def require_idle(policy):
    reason = idle_reason(policy.get("idleProcess"))
    if reason:
        raise Busy(reason)


def check_destinations(tool, prefix):
    slot, entry, _ = adapter.paths(tool, prefix)
    for path in (prefix, entry.parent, prefix / "lib", slot.parent, slot, slot / "bin"):
        if not adapter.exists(path):
            continue
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError(f"目录所有者或写权限异常：{path}")
    if adapter.exists(slot):
        rpm.trusted_file(slot / "bin" / tool)
        rpm.trusted_file(slot / ".pto-package.json")


def inspect_binary(tool, prefix, inventory):
    slot, entry, relative = adapter.paths(tool, prefix)
    if not adapter.npm_bin_link(entry, slot, relative):
        raise ValueError("本地入口与 PTO 安装目录不匹配")
    record = json.loads((slot / ".pto-package.json").read_bytes())
    digest = rpm.file_digest(slot / relative)
    # Older PTO packages had no executable digest. Add one on their next switch.
    if not isinstance(record, dict) or record.get("digest", digest) != digest:
        raise ValueError("受管入口内容已变化，请核对安装来源")
    native_info, managed = adapter.inspect(tool, prefix, rpm.SYSTEM_BIN)
    inventory.update(native_info)
    if not managed or inventory["presence"] != "present":
        raise ValueError("本地入口或 PTO 安装记录不匹配")
    if record.get("rpmBackup"):
        rpm.trusted_file(rpm.DNF_CONFIG)
        config = rpm.DNF_CONFIG.read_text()
        if rpm.dnf_exclusion(config, tool) != config:
            raise ValueError("迁移后的 DNF 排除项已变化，需核对")
    inventory["management"].update(state="managed", provider="PTO", entry=str(entry), digest=digest)
    inventory["capabilities"] = ["probe", CHECK, "update", "rollback"]


def block(inventory, detail):
    inventory["management"]["state"] = "blocked"
    inventory["management"]["reason"] = detail
    inventory["capabilities"] = ["probe", CHECK] if inventory["presence"] == "present" else ["probe"]
    return inventory


def inspect_rpm(tool, policy, entry, inventory):
    rpm.trusted_file(entry)
    if policy["rpm"] == "migrate":
        version = adapter.observed_version(tool, entry)
        inventory.update(installedVersion=version, runningVersion=version)
    rpm.require_dnf()
    package = rpm.package_info(tool)
    m = inventory["management"]
    m.update(provider="RPM", entry=str(entry), identity=package.identity, digest=package.digest)
    rpm.trusted_file(rpm.DNF_CONFIG)
    config = rpm.DNF_CONFIG.read_text()
    desired = rpm.dnf_exclusion(config, tool)
    if policy["rpm"] == "migrate":
        if tool == "tmux" and adapter.tmux_version(package.version) != version:
            raise ValueError("tmux 入口版本与 RPM 记录不一致")
        check = rpm.command("/usr/bin/rpm", "--test", "--erase", package.identity)
        if check.returncode:
            raise ValueError("模拟移除原 RPM 失败，请检查依赖和 RPM 数据库访问权限")
        inventory["capabilities"] = ["probe", CHECK, ADOPT]
        m["state"] = "migrate"
        m["impact"] = "先验证回退包，再移除原 RPM、切换入口并从 DNF 常规升级中排除此工具。请确认脚本不依赖原路径。"
        return

    import netbird
    netbird.verify_vendor(package)
    installed = "v" + package.version
    inventory["installedVersion"] = installed
    if netbird.cli_version(entry) != installed:
        raise ValueError("NetBird 入口版本与 RPM 记录不一致")
    marker = rpm.marker_path(tool)
    managed = adapter.exists(marker)
    record = {}
    if managed:
        rpm.trusted_file(marker)
        record = json.loads(marker.read_bytes())
        if not isinstance(record, dict) or record.get("identity") != package.identity or record.get("digest") != package.digest:
            raise ValueError("NetBird 已被外部升级或替换，需核对安装来源")
    if desired != config and managed:
        raise ValueError("DNF 自动更新排除项已变化，需核对")
    try:
        actual, _ = netbird.daemon_status()
    except TRANSIENT_ERRORS:
        actual = ""
    # A restricted daemon socket may be available only to the root verifier.
    # Reuse its confirmation only for the same systemd service invocation.
    if not actual and record.get("invocation") and record["invocation"] == netbird.active_invocation():
        actual = installed
    if actual:
        inventory["runningVersion"] = actual
    m["state"] = "managed" if managed else "adopt"
    m["impact"] = ("更换 NetBird RPM 可能重启服务并中断管理网络。请确认已有独立登录通道。"
                   if managed else "保留 NetBird 当前版本和服务，将此包排除在 DNF 常规升级之外。")
    inventory["capabilities"] = ["probe", CHECK, "update", "rollback"] if managed else ["probe", CHECK, ADOPT]


def observe(tool, policy, prefix=None):
    validate_policy(tool, policy)
    prefix = prefix or adapter.PREFIX
    local = prefix / "bin" / tool
    system = rpm.SYSTEM_BIN / tool
    m = {"state": "blocked"}
    inv = {"presence": "unknown", "capabilities": ["probe"], "management": m}
    try:
        adapter.platform_key()
        native = policy["provider"] == "binary"
        local_exists = adapter.exists(local)
        system_exists = adapter.exists(system)
        if system_exists or local_exists:
            inv["presence"] = "present"
            m["entry"] = str(local if local_exists else system)
        if native:
            check_destinations(tool, prefix)
        if local_exists and system_exists:
            raise ValueError("存在多个系统入口，请先核对命令来源")
        if native and (local_exists or adapter.exists(adapter.paths(tool, prefix)[0])):
            if system_exists:
                raise ValueError("原 RPM 与 PTO 安装目录同时存在")
            inspect_binary(tool, prefix, inv)
        elif local_exists:
            raise ValueError("该入口不属于可接管的系统 RPM")
        elif system_exists:
            inspect_rpm(tool, policy, system, inv)
            if m["state"] == "migrate":
                m["destination"] = str(local)
        else:
            inv["presence"] = "absent"
            if not native:
                import netbird
                if adapter.exists(rpm.marker_path(tool)):
                    raise ValueError("存在接管记录但原 RPM 入口已丢失")
                rpm.require_dnf()
                netbird.require_fresh_host()
                rpm.trusted_file(rpm.DNF_CONFIG)
                rpm.dnf_exclusion(rpm.DNF_CONFIG.read_text(), tool)
            return {"presence": "absent", "capabilities": ["probe", "install"]}
        busy = idle_reason(policy.get("idleProcess"))
        if busy:
            inv["idleBlockers"] = {a: busy for a in inv["capabilities"] if a in WRITES}
        return inv
    except TRANSIENT_ERRORS as error:
        return block(inv, str(error)[:300])


def check_summary(inv):
    m = inv.get("management", {})
    if m.get("reason"):
        return m["reason"]
    if inv.get("idleBlockers"):
        return "等待空闲 · " + next(iter(inv["idleBlockers"].values()))
    return {"adopt": "可原地接管，保留当前版本", "migrate": "需迁移，执行前将下载并验证回退包",
            "managed": "已受管"}.get(m.get("state"), "未安装")


def decide(task, inv):
    action = task["action"]
    # Installation may have completed between the Agent probe and this check.
    # An exact match is a no-op, not permission to install over an existing tool.
    if (action == "install" and inv["presence"] == "present"
            and inv.get("management", {}).get("state") == "managed"
            and inv.get("installedVersion") == inv.get("runningVersion") == task["targetVersion"]):
        return adapter.decision(action, task["targetVersion"], inv)
    if action not in inv["capabilities"]:
        return "conflict", check_summary(inv)
    if action == ADOPT:
        expected = dict(inv["management"], version=inv["installedVersion"])
        if task.get("adoption") != expected:
            return "conflict", "原安装已变化或缺少接管预览，请使用新版 Center 重新检查"
        if inv["management"]["state"] == "migrate" and adapter.numbers(task["targetVersion"]) < adapter.numbers(inv["installedVersion"]):
            return "conflict", "接管迁移不能隐式降级，请选择相同或更高版本"
        return "succeeded", check_summary(inv)
    return adapter.decision(action, task["targetVersion"], inv)


def handle(tool, policy, task):
    action = task["action"]
    if task["tool"] != tool or action not in ("probe", CHECK, *WRITES):
        raise ValueError("工具或动作与接管策略不匹配")
    inv = observe(tool, policy)
    if action in ("probe", CHECK):
        status = "conflict" if action == CHECK and inv.get("management", {}).get("state") == "blocked" else "succeeded"
        return {"status": status, "summary": check_summary(inv), "data": inv}
    status, summary = decide(task, inv)
    # This is still preflight. Only the separate executor can change the host.
    if status == "succeeded" and action in inv.get("idleBlockers", {}):
        status, summary = "waiting-idle", inv["idleBlockers"][action]
    result = {"status": status, "summary": summary}
    if action == "install":
        result["phases"] = {"preflight": {"state": status, "summary": summary}}
    return result


def main(tool, policy):
    try:
        result = handle(tool, policy, json.load(sys.stdin))
    except TRANSIENT_ERRORS as error:
        result = {"status": "failed", "summary": str(error)[:300]}
    print(json.dumps(result, ensure_ascii=False))
