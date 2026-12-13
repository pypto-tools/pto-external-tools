"""Pin vendor RPMs from the official release and verify the running daemon separately."""
import json
import re
import subprocess
import time

import native
from adapter import numbers
from rpm_provider import command, package_absent

SIGNER = "dffeab2fd267a61f"
UPSTREAM = "netbirdio/netbird"
ARCHES = {"linux-x64": "amd64", "linux-arm64": "arm64"}


def asset_url(version, arch):
    return f"https://github.com/{UPSTREAM}/releases/download/{version}/netbird_{version[1:]}_linux_{arch}.rpm"


def validate(recipe, version):
    numbers(version)
    if (recipe.get("format"), recipe.get("tool"), recipe.get("version")) != (3, "netbird", version):
        raise ValueError("NetBird RPM 版本与任务不一致")
    if set(recipe["assets"]) != set(ARCHES):
        raise ValueError("NetBird 缺少双架构 RPM")
    for key, arch in ARCHES.items():
        asset = recipe["assets"][key]
        if asset["url"] != asset_url(version, arch) or not re.fullmatch("[a-f0-9]{64}", asset["digest"]):
            raise ValueError("NetBird 官方 RPM 地址或摘要异常")


def resolve(target):
    ref = "latest"
    if target != "latest":
        target = "v" + target.removeprefix("v")
        numbers(target)
        ref = "tags/" + target
    data = json.loads(native.read_metadata(f"https://api.github.com/repos/{UPSTREAM}/releases/{ref}"))
    version = data["tag_name"]
    if data["draft"] or data["prerelease"] or target not in ("latest", version):
        raise ValueError("NetBird 发布版本不符合选择")
    numbers(version)
    recipe = {"format": 3, "tool": "netbird", "version": version, "assets": {}}
    for key, arch in ARCHES.items():
        url = asset_url(version, arch)
        item, = [a for a in data["assets"] if a["browser_download_url"] == url]
        if not str(item["digest"]).startswith("sha256:"):
            raise ValueError("NetBird 官方 RPM 缺少 SHA-256")
        recipe["assets"][key] = {"url": url, "digest": item["digest"][7:]}
    validate(recipe, version)
    return recipe


def verify_vendor(package):
    if package.signer != SIGNER:
        raise ValueError("NetBird RPM 的签名身份与官方仓库不符")
    numbers("v" + package.version)


def cli_version(entry):
    result = command(str(entry), "version", timeout=8)
    if result.returncode:
        raise ValueError("无法读取 NetBird 命令版本")
    version = "v" + result.stdout.strip().removeprefix("v")
    numbers(version)
    return version


def require_fresh_host():
    # A missing command does not prove that another service installation
    # (for example in /opt) is absent. Never replace that unit implicitly.
    unit = command("/usr/bin/systemctl", "show", "netbird.service", "-p", "LoadState", "--value", timeout=5)
    if unit.returncode not in (0, 4) or unit.stdout.strip() != "not-found":
        raise ValueError("无法确认 NetBird 服务缺失，请先核对现有服务和入口")
    if not package_absent("netbird"):
        raise ValueError("无法确认 NetBird RPM 缺失，请先核对软件包和入口")


def active_invocation():
    result = command("/usr/bin/systemctl", "show", "netbird.service", "-p", "ActiveState", "-p", "InvocationID", timeout=5)
    if result.returncode:
        return ""
    fields = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    instance = fields.get("InvocationID", "")
    if fields.get("ActiveState") == "active" and re.fullmatch("[a-f0-9]{32}", instance) and instance != "0" * 32:
        return instance
    return ""


def daemon_status():
    result = command("/usr/bin/netbird", "status", "--json", timeout=8)
    if result.returncode:
        return "", False
    data = json.loads(result.stdout)
    if not isinstance(data, dict) or not isinstance(data.get("daemonVersion"), str):
        raise ValueError("NetBird 返回了无法核实的服务状态")
    version = "v" + data["daemonVersion"].removeprefix("v")
    numbers(version)
    management = data.get("management")
    return version, isinstance(management, dict) and management.get("connected") is True


def wait_ready(version, require_connection=True, timeout=90):
    deadline = time.monotonic() + timeout
    while True:
        try:
            instance = active_invocation()
            if instance:
                actual, connected = daemon_status()
                if actual == version and (connected or not require_connection) and active_invocation() == instance:
                    return instance
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            pass
        if time.monotonic() >= deadline:
            raise ValueError("NetBird 守护进程版本或管理连接验收超时")
        time.sleep(2)
