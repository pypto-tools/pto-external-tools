"""Read RPM provenance without running package scripts or trusting a CLI's PATH."""
from dataclasses import dataclass
import hashlib
import importlib.util
import os
from pathlib import Path
import platform
import re
import stat
import subprocess

SYSTEM_BIN = Path("/usr/bin")
STATE = Path("/var/lib/pto-external-tools")
DNF_CONFIG = Path("/etc/dnf/dnf.conf")
RPM_FORMAT = ("%{NAME}|%{EPOCHNUM}|%{VERSION}|%{RELEASE}|%{ARCH}|%{RSAHEADER:pgpsig}|%{FILEDIGESTALGO}\n"
              "[%{FILENAMES}\t%{FILEDIGESTS}\n]")


@dataclass(frozen=True)
class Package:
    name: str
    version: str
    release: str
    arch: str
    signer: str
    digest: str

    @property
    def identity(self):
        return f"{self.name}-{self.version}-{self.release}.{self.arch}"


def command(*args, timeout=30):
    return subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                          timeout=timeout, env={**os.environ, "LC_ALL": "C", "PATH": "/usr/sbin:/usr/bin:/sbin:/bin"})


def require_dnf():
    if not importlib.util.find_spec("dnf") or any(not (SYSTEM_BIN / cmd).is_file() for cmd in ("dnf", "rpm", "rpmkeys")):
        raise ValueError("需要 DNF 4、RPM 及系统 Python 的 dnf 模块")


def trusted_file(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError(f"文件归属或权限异常：{path}")


def file_digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def package_info(tool, archive=None):
    entry = SYSTEM_BIN / tool
    if archive is None:
        trusted_file(entry)
    proc = command("/usr/bin/rpm", "-qp" if archive else "-qf", "--queryformat", RPM_FORMAT, archive or entry)
    if proc.returncode:
        raise ValueError(f"无法确认 {entry} 由 {tool} RPM 管理")
    first, *files = proc.stdout.splitlines()
    name, epoch, version, release, arch, signature, algorithm = first.split("|")
    if (name != tool or epoch != "0" or arch != platform.machine() or algorithm != "8"
            or any("|" in line for line in files)
            or not re.fullmatch(r"[A-Za-z0-9._+]+", version) or not re.fullmatch(r"[A-Za-z0-9._+]+", release)):
        raise ValueError("RPM 的名称、架构、版本或文件摘要算法不符合接管要求")
    signer = re.search(r"Key ID ([a-fA-F0-9]{16})$", signature)
    if not signer:
        raise ValueError("无法确认原 RPM 的签名身份")
    matches = [line.split("\t")[1] for line in files if line.startswith(str(entry) + "\t")]
    if len(matches) != 1 or not re.fullmatch("[a-f0-9]{64}", matches[0]):
        raise ValueError("RPM 缺少可核对的唯一命令入口")
    if archive is None and file_digest(entry) != matches[0]:
        raise ValueError(f"{entry} 已被修改，与 RPM 记录的摘要不一致")
    return Package(name, version, release, arch, signer[1].lower(), matches[0])


def verified_archive(tool, path):
    trusted_file(path)
    result = command("/usr/bin/rpmkeys", "--checksig", "--verbose", path, timeout=90)
    if result.returncode or not re.search(r"Signature.*: OK\s*$", result.stdout, re.MULTILINE):
        raise ValueError("RPM 签名未通过，请核对本机受信任的发布公钥")
    return package_info(tool, path)


def marker_path(tool):
    return STATE / (tool + ".json")


def package_absent(tool):
    result = command("/usr/bin/rpm", "-q", "--quiet", tool)
    return result.returncode == 1 and not result.stderr.strip()


def dnf_exclusion(config, tool):
    """Preserve unrelated DNF settings. Reject ambiguous multiline or duplicate options."""
    lines = config.splitlines(keepends=True)
    sections = [i for i, line in enumerate(lines) if re.match(r"^\s*\[main\]\s*$", line, re.I)]
    if len(sections) != 1 or not lines[sections[0]].startswith("[main]"):
        raise ValueError("DNF 配置缺少唯一的 [main] 段")
    start = sections[0] + 1
    end = next((i for i in range(start, len(lines)) if lines[i].lstrip().startswith("[")), len(lines))
    options = [i for i in range(start, end) if re.match(r"^\s*(?:excludepkgs|exclude)\s*=", lines[i], re.I)]
    if len(options) > 1:
        raise ValueError("DNF 中存在多条软件包排除设置，请核对")
    if options:
        i = options[0]
        line = lines[i]
        # libdnf treats indented text as a continuation of the previous
        # option and does not recognize differently cased exclusion keys.
        if not re.match(r"^(?:excludepkgs|exclude)[ \t]*=", line):
            raise ValueError("DNF 排除设置必须是独立、顶格的小写选项，请人工核对")
        value = line.split("=", 1)[1].strip(" \t\r\n")
        # libdnf strips an enclosing pair of quotes from the entire list.
        # Preserve the pair, spacing and line ending when inserting a name.
        quoted = len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]
        if quoted:
            value = value[1:-1]
        ambiguous = any(c in "#;\\\"'" or (c.isspace() and c != " ") for c in value)
        if ambiguous or (i + 1 < end and re.match(r"^\s+\S", lines[i + 1])):
            raise ValueError("DNF 排除设置格式复杂，请人工核对")
        if tool in re.split(r"[, ]+", value):
            return config
        pos = len(line.rstrip(" \t\r\n")) - int(quoted)
        separator = " " if value and not value.endswith((" ", ",")) else ""
        lines[i] = line[:pos] + separator + tool + line[pos:]
    else:
        if not lines[start - 1].endswith("\n"):
            lines[start - 1] += "\n"
        lines.insert(start, "excludepkgs=" + tool + "\n")
    return "".join(lines)
