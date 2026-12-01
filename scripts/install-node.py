#!/usr/bin/python3
"""Install fixed native-maintenance units for a local pto-executor."""
import hashlib
import os
import subprocess
import sys
import tempfile
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "node"
sys.path.insert(0, str(SOURCE))
from adapter import NPM_TOOLS, TOOLS, WRITES
from maintenance import directory, sync_dir

MARK = "# Managed by pto-external-tools\n"


def publish(path, data, mode):
    if path.is_symlink():
        raise ValueError(f"unexpected symlink: {path}")
    if path.exists():
        st = path.stat()
        if not path.is_file() or st.st_uid != 0 or st.st_mode & 0o022:
            raise ValueError(f"untrusted existing file: {path}")
        old = path.read_bytes()
        if old == data:
            return
        if not (path.suffix == ".service" and old.startswith(MARK.encode())):
            raise ValueError(f"existing file has different content: {path}")
    with tempfile.NamedTemporaryFile(dir=path.parent) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fchmod(tmp.fileno(), mode)
        os.fsync(tmp.fileno())
        # Keep the temporary file under its original name for cleanup.
        with tempfile.TemporaryDirectory(dir=path.parent) as work:
            staged = Path(work) / "file"
            os.link(tmp.name, staged)
            os.replace(staged, path)
        sync_dir(path.parent)


def install():
    if os.geteuid() != 0:
        raise ValueError("请由节点管理员运行")
    modules = Path("/usr/local/lib/node_modules")
    units = Path("/etc/systemd/system")
    lib = Path("/usr/local/libexec/pto-external-tools")
    files = {name: (SOURCE / name).read_bytes() for name in ("adapter.py", "packages.py", "native.py", "maintenance.py")}
    revision = hashlib.sha256(b"".join(hashlib.sha256(v).digest() for v in files.values())).hexdigest()
    image = lib / revision
    native = Path("/usr/local/lib/pto-external-tools")
    for path in (native, modules, Path("/usr/local/bin"), units, image):
        for d in [*reversed(path.parents), path]:
            directory(d, create=True)
    for name, data in files.items():
        publish(image / name, data, 0o644)
    for tool in TOOLS:
        for action in WRITES:
            unit = f"""[Unit]
Description=PTO {tool} {action} task %i

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -EsB {image}/maintenance.py {tool} {action} %i
UMask=0022
TimeoutStartSec=30min
NoNewPrivileges=yes
ProtectHome=yes
ProtectSystem=strict
ReadWritePaths=/usr/local/bin {modules if tool in NPM_TOOLS else native}
PrivateTmp=yes
RestrictSUIDSGID=yes
"""
            publish(units / f"pto-maint-{tool}-{action}@.service", (MARK + unit).encode(), 0o644)
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    print(f"已安装 {len(TOOLS)} 个工具的 {len(TOOLS) * len(WRITES)} 个维护单元")


if __name__ == "__main__":
    try:
        install()
    except (OSError, ValueError, subprocess.CalledProcessError) as e:
        sys.exit(str(e))
