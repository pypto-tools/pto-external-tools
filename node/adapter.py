#!/usr/bin/python3
"""Standalone pto-center adapter; shared by the signed tool bundles."""
import json
import os
import platform
import pwd
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

NPM_TOOLS = {
    "codex-cli": ("@openai/codex", "codex", "bin/codex.js"),
    "claude-code": ("@anthropic-ai/claude-code", "claude", "bin/claude.exe"),
}
NATIVE_COMMANDS = {"antigravity": "agy", "fish": "fish", "tmux": "tmux", "herdr": "herdr", "miniconda": "conda"}
TOOLS = {**NPM_TOOLS, **{tool: (tool, cmd, "bin/" + cmd) for tool, cmd in NATIVE_COMMANDS.items()}}
WRITES = ("install", "update", "rollback")
PREFIX = Path("/usr/local")
NUMBER = r"(?:0|[1-9][0-9]{0,8})"
STABLE = re.compile(rf"v({NUMBER})\.({NUMBER})\.({NUMBER})")


def numbers(version):
    match = STABLE.fullmatch(version) if isinstance(version, str) else None
    if not match:
        raise ValueError("需要确切的稳定版本 vX.Y.Z")
    return tuple(map(int, match.groups()))


def tmux_version(upstream):
    match = re.fullmatch(rf"({NUMBER})\.({NUMBER})([a-z]?)", upstream)
    if not match:
        raise ValueError("unsupported tmux release: " + upstream)
    major, minor, letter = match.groups()
    return f"v{major}.{minor}.{ord(letter) - 96 if letter else 0}"


def platform_key():
    arch = {"aarch64": "arm64", "x86_64": "x64"}.get(platform.machine())
    if sys.platform != "linux" or not arch:
        raise ValueError("仅支持 Linux amd64 和 arm64")
    try:
        libc = os.confstr("CS_GNU_LIBC_VERSION") or ""
    except (ValueError, OSError):
        libc = ""
    if not libc.startswith("glibc "):
        raise ValueError("此发行目录适用于 glibc Linux")
    return "linux-" + arch


def exists(path):
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def observed_version(tool, entry):
    with tempfile.TemporaryDirectory(prefix="pto-cli-version-") as home:
        identity = {}
        if os.geteuid() == 0:
            user = pwd.getpwnam("nobody")
            os.chown(home, user.pw_uid, user.pw_gid)
            identity = dict(user=user.pw_uid, group=user.pw_gid, extra_groups=[])
        flag = "-V" if tool == "tmux" else "--version"
        proc = subprocess.run([str(entry), flag], cwd=home,
                              env={"HOME": home, "LANG": "C", "PATH": "/usr/local/bin:/usr/bin:/bin",
                                   "DISABLE_AUTOUPDATER": "1"}, **identity,
                              capture_output=True, text=True, timeout=20)
    patterns = {
        "codex-cli": r"codex-cli ([0-9.]+)",
        "claude-code": r"([0-9.]+) \(Claude Code\)",
        "fish": r"fish, version ([0-9.]+)",
        "tmux": r"tmux ([0-9.]+[a-z]?)",
        "herdr": r"(?:herdr )?v?([0-9.]+)",
        "antigravity": r"(?:(?:Antigravity CLI|agy) )?v?([0-9.]+)",
        "miniconda": r"conda ([0-9.]+)",
    }
    match = re.fullmatch(patterns[tool], proc.stdout.strip(), re.IGNORECASE)
    if proc.returncode or not match:
        raise ValueError(f"无法从 {tool} 入口确认版本: {proc.stdout.strip()[:120]}")
    if tool == "tmux":
        return tmux_version(match.group(1))
    version = "v" + match.group(1)
    if tool == "miniconda":
        marker = entry.resolve().parents[1] / ".pto-miniconda.json"
        if marker.is_file():
            identity = json.loads(marker.read_bytes())
            if identity["conda"] != version:
                raise ValueError("Miniconda base 的 conda 版本已变化")
            version = identity["version"]
    numbers(version)
    return version


def paths(tool, prefix):
    package, command, relative_bin = TOOLS[tool]
    if tool in NATIVE_COMMANDS:
        return prefix / "lib/pto-external-tools" / tool, prefix / "bin" / command, relative_bin
    return prefix / "lib/node_modules" / package, prefix / "bin" / command, relative_bin


def npm_bin_link(entry, slot, relative_bin):
    return entry.is_symlink() and Path(os.path.normpath(entry.parent / os.readlink(entry))) == slot / relative_bin


def inspect(tool, prefix=PREFIX, other_bin=Path("/usr/bin")):
    package, command, _ = TOOLS[tool]
    slot, entry, relative_bin = paths(tool, prefix)
    standard = npm_bin_link(entry, slot, relative_bin)
    if not exists(slot) and (not exists(entry) or standard):
        other = other_bin / command
        if not exists(other):
            return {"presence": "absent"}, True
        entry, standard = other, False
    if not exists(entry):
        raise ValueError("发现软件包目录但缺少命令入口，请核对安装")
    version = observed_version(tool, entry)
    if standard and slot.is_dir() and not slot.is_symlink():
        metadata = "package.json" if tool in NPM_TOOLS else ".pto-package.json"
        meta = json.loads((slot / metadata).read_bytes())
        standard = meta.get("name") == package and "v" + str(meta.get("version")) == version
    else:
        standard = False
    return {"presence": "present", "installedVersion": version, "runningVersion": version}, standard


def decision(action, target, inventory):
    desired = numbers(target)
    if action == "install":
        return ("succeeded", "可以首次安装") if inventory["presence"] == "absent" else ("skipped", "已有安装")
    if inventory["presence"] != "present":
        return "skipped", "未安装"
    current = numbers(inventory["installedVersion"])
    if current == desired:
        return "skipped", "已是目标版本"
    if (action == "update") != (desired > current):
        return "conflict", "更新需选择更高版本，回退需选择更低版本"
    return "succeeded", "版本方向已确认"


def host_capabilities(tool, standard):
    if not standard:
        return ["probe"], "当前安装方式支持只读盘点"
    try:
        platform_key()
        if tool == "codex-cli" and not shutil.which("node", path="/usr/local/bin:/usr/bin:/bin"):
            raise ValueError("缺少 Codex npm 入口所需的 Node.js")
    except ValueError as err:
        return ["probe"], str(err)
    units = Path("/etc/systemd/system")
    writes = [action for action in WRITES if (units / f"pto-maint-{tool}-{action}@.service").is_file()]
    return ["probe", *writes], "已盘点" if len(writes) == len(WRITES) else "请核对外部工具维护单元"


def handle(task):
    tool, action = task["tool"], task["action"]
    if tool not in TOOLS or action not in ("probe", *WRITES):
        raise ValueError("未知工具或动作")
    try:
        inventory, standard = inspect(tool)
    except (OSError, ValueError, subprocess.SubprocessError) as err:
        inventory = {"presence": "unknown", "capabilities": ["probe"]}
        return {"status": "succeeded" if action == "probe" else "unknown", "data": inventory, "summary": str(err)}
    inventory["capabilities"], summary = host_capabilities(tool, standard)
    if action == "probe":
        return {"status": "succeeded", "data": inventory, "summary": summary}
    if action not in inventory["capabilities"]:
        status = "skipped"
    else:
        status, summary = decision(action, task["targetVersion"], inventory)
    result = {"status": status, "summary": summary}
    if action == "install":
        result["phases"] = {"preflight": {"state": status, "summary": summary}}
    return result


if __name__ == "__main__":
    try:
        response = handle(json.load(sys.stdin))
    except (KeyError, OSError, TypeError, ValueError) as error:
        response = {"status": "failed", "summary": str(error)}
    print(json.dumps(response, ensure_ascii=False))
