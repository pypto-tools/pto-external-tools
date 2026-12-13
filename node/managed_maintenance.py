"""Root-only, signed lifecycle for verified RPMs and PTO-managed binaries."""
from contextlib import ExitStack, contextmanager, nullcontext
import errno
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
import maintenance
import native
import rpm_provider as rpm


class RecoveryNeeded(Exception):
    """Recovery of a package or its management state could not be verified."""


def file_contents(path):
    if not adapter.exists(path):
        return None
    rpm.trusted_file(path)
    return path.read_bytes()


def atomic_write(path, data, expected):
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        tmp = Path(directory) / "new"
        with tmp.open("xb") as f:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), 0o644)
            if path.exists():
                rpm.trusted_file(path)
                original = path.stat()
                os.fchown(f.fileno(), original.st_uid, original.st_gid)
                shutil.copystat(path, tmp, follow_symlinks=False)
            os.fsync(f.fileno())
        if file_contents(path) != expected:
            raise ValueError(f"{path} 已变化，请重新检查")
        os.replace(tmp, path)
        maintenance.sync_dir(path.parent)


@contextmanager
def reversible_write(path, original, desired):
    """Undo only our own replacement, including a failure in directory fsync."""
    if original == desired:
        yield
        return
    try:
        atomic_write(path, desired, original)
        yield
    except Exception:
        try:
            if file_contents(path) == desired:
                if original is None:
                    path.unlink()
                    maintenance.sync_dir(path.parent)
                else:
                    atomic_write(path, original, desired)
            if file_contents(path) != original:
                raise ValueError("文件内容已变化")
        except Exception as recovery:
            raise RecoveryNeeded(f"无法核实文件已恢复，请核对 {path}") from recovery
        raise


def ensure_directory(path, mode=0o755):
    for parent in reversed(path.parents):
        maintenance.directory(parent)
    if not adapter.exists(path):
        path.mkdir(mode=mode)
        path.chmod(mode)
    maintenance.directory(path)
    if mode == 0o700 and path.stat().st_mode & 0o077:
        raise ValueError(f"回退目录需要私有权限：{path}")
    # A previous mkdir may have succeeded even though its parent sync failed.
    maintenance.sync_dir(path.parent)


def save_backup(package, source=None):
    folder = rpm.STATE / "backups"
    ensure_directory(folder, 0o700)
    dest = folder / (package.identity + ".rpm")
    if not adapter.exists(dest):
        with tempfile.TemporaryDirectory(dir=folder) as tmp:
            if source is not None:
                shutil.copyfile(source, Path(tmp) / "candidate.rpm")
            else:
                result = rpm.command("/usr/bin/dnf", "-q", "--disableexcludes=main", "download",
                                     "--destdir=" + tmp, package.identity, timeout=300)
                if result.returncode:
                    raise ValueError(f"无法下载 {package.identity} 回退包，请核对仓库和 dnf download 插件")
            files = list(Path(tmp).glob("*.rpm"))
            if len(files) != 1 or rpm.verified_archive(package.name, files[0]) != package:
                raise ValueError("回退包与原安装的版本、签名或程序摘要不符")
            files[0].chmod(0o600)
            with files[0].open("rb") as f:
                os.fsync(f.fileno())
            os.rename(files[0], dest)
    if (rpm.verified_archive(package.name, dest) != package
            or source is not None and rpm.file_digest(dest) != rpm.file_digest(source)):
        raise ValueError("已保存的回退包与当前系统 RPM 不一致")
    # A cached RPM may come from a rename whose directory sync failed.
    maintenance.sync_dir(folder)
    return dest


def transaction(tool, current, target, archive, before_write=None):
    """Resolve locally and execute exactly the reviewed one-package transaction."""
    import dnf
    with dnf.Base() as base:
        # Read no configured repositories and bypass the local hold only for
        # the exact name reviewed below. All RPM inputs are already on disk.
        base.conf.disable_excludes = ["main"]
        base.conf.clean_requirements_on_remove = False
        base.conf.install_weak_deps = False
        base.fill_sack(load_system_repo=True, load_available_repos=False)
        installed = list(base.sack.query().installed().filter(name=tool))
        if [str(p) for p in installed] != ([current.identity] if current else []):
            raise ValueError("DNF 检测到原安装已变化，请重新盘点")
        if target is None:
            base.remove(current.identity)
        else:
            if rpm.verified_archive(tool, archive) != target:
                raise ValueError("待安装的 RPM 校验失败")
            candidate, = base.add_remote_rpms([str(archive)])
            if not current:
                base.package_install(candidate)
            elif candidate < installed[0]:
                base.package_downgrade(candidate, strict=True)
            else:
                base.package_upgrade(candidate)
        base.resolve()
        removed = [str(p) for p in base.transaction.remove_set]
        added = [str(p) for p in base.transaction.install_set]
        if removed != ([current.identity] if current else []) or added != ([target.identity] if target else []):
            raise ValueError("DNF 事务会涉及未授权的软件包，已停止")
        if current and rpm.package_info(tool) != current:
            raise ValueError("RPM 来源或入口内容在事务前发生变化")
        if not current and adapter.exists(rpm.SYSTEM_BIN / tool):
            raise ValueError("系统入口已被占用")
        if before_write:
            before_write()
        base.do_transaction()


def restore_rpm(tool, old, backup, candidate=None):
    def installed():
        if adapter.exists(rpm.SYSTEM_BIN / tool):
            return rpm.package_info(tool)
        if not rpm.package_absent(tool):
            raise RecoveryNeeded(f"{tool} 入口缺失但无法确认 RPM 已移除")
        return None

    current = installed()
    if current == old:
        return
    if current and current != candidate:
        raise RecoveryNeeded("恢复时发现其他来源的安装，请核对本机")
    transaction(tool, current, old, backup)
    if installed() != old:
        raise RecoveryNeeded("未能恢复原 RPM 状态")


def check_source(tool, policy, before):
    now = adoption.observe(tool, policy)
    if any(now.get(k) != before.get(k) for k in ("management", "presence", "installedVersion", "capabilities")):
        raise ValueError("安装来源或版本已变化，请重新检查")
    adoption.require_idle(policy)


def apply_binary(tool, policy, task, recipe, before):
    prefix = adapter.PREFIX
    slot, entry, relative = adapter.paths(tool, prefix)
    for folder in (prefix / "bin", prefix / "lib", slot.parent):
        ensure_directory(folder)
    version = task["targetVersion"]
    existing = before.get("management", {}).get("state") == "managed"
    old = rpm.package_info(tool) if task["action"] == adoption.ADOPT else None
    backup = save_backup(old) if old else None
    with tempfile.TemporaryDirectory(prefix=".pto-stage-" + tool + "-", dir=slot.parent) as tmp:
        work = Path(tmp)
        work.chmod(0o755)
        staged = work / "package"
        native.materialize(tool, recipe, adapter.platform_key(), staged)
        for directory in (staged, staged / "bin"):
            directory.chmod(0o755)
        metadata = staged / ".pto-package.json"
        record = json.loads(metadata.read_bytes())
        record["digest"] = rpm.file_digest(staged / relative)
        if old:
            record["rpmBackup"] = old.identity
        elif existing:
            prior = json.loads((slot / ".pto-package.json").read_bytes())
            if "rpmBackup" in prior:
                record["rpmBackup"] = prior["rpmBackup"]
        metadata.write_text(json.dumps(record))
        metadata.chmod(0o644)
        if adapter.observed_version(tool, staged / relative) != version:
            raise ValueError("签名候选程序的版本与目标不符")
        for file in (staged / relative, metadata):
            with file.open("rb") as stream:
                os.fsync(stream.fileno())
        for path, _, _ in os.walk(staged, topdown=False):
            maintenance.sync_dir(path)
        check_source(tool, policy, before)
        with hold_for_center(tool) if old else nullcontext():
            switch_binary(tool, policy, before, version, staged, existing, old, backup)


@contextmanager
def block_launches(executable):
    # On Linux an executable cannot be opened for writing while running, and
    # execve cannot launch it while this descriptor is open. Never truncate or
    # write to the file. An existing user wins the race and defers maintenance.
    try:
        fd = os.open(executable, os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError as error:
        if error.errno == errno.ETXTBSY:
            raise adoption.Busy(f"{executable.name} 正在使用，等待空闲") from error
        raise
    try:
        yield
    finally:
        os.close(fd)


def switch_binary(tool, policy, before, version, staged, existing, old, backup):
    slot, entry, relative = adapter.paths(tool, adapter.PREFIX)
    switched = linked = started = False

    def confirm_source():
        nonlocal started
        check_source(tool, policy, before)
        guard.enter_context(block_launches(rpm.SYSTEM_BIN / tool))
        adoption.require_idle(policy)
        started = True

    try:
        if old:
            with ExitStack() as guard:
                transaction(tool, old, None, None, confirm_source)
            if adapter.exists(rpm.SYSTEM_BIN / tool) or not rpm.package_absent(tool):
                raise ValueError("无法确认原 RPM 和系统入口已移除")
        if existing:
            maintenance.directory(slot)
            with block_launches(slot / relative):
                adoption.require_idle(policy)
                maintenance.exchange(staged, slot)
                switched = True
        else:
            adoption.require_idle(policy)
            if adapter.exists(slot) or adapter.exists(entry):
                raise ValueError("目标路径已被占用")
            os.rename(staged, slot)
            switched = True
            entry.symlink_to(os.path.relpath(slot / relative, entry.parent))
            linked = True
            maintenance.sync_dir(entry.parent)
        maintenance.sync_dir(slot.parent)
        after = {"management": {}}
        adoption.inspect_binary(tool, adapter.PREFIX, after)
        if after.get("installedVersion") != version or adapter.exists(rpm.SYSTEM_BIN / tool):
            raise ValueError("切换后未读回唯一且受管的目标版本")
    except Exception as error:
        if started or switched:
            try:
                if switched:
                    # A user may already be running the newly published binary.
                    # Never silently revert the entry underneath that session.
                    with block_launches(slot / relative):
                        if linked:
                            if not adapter.npm_bin_link(entry, slot, relative):
                                raise RecoveryNeeded("修复期间出现未知入口")
                            entry.unlink()
                            maintenance.sync_dir(entry.parent)
                        if existing:
                            maintenance.exchange(staged, slot)
                        else:
                            os.rename(slot, staged)
                    maintenance.sync_dir(slot.parent)
                if started:
                    restore_rpm(tool, old, backup)
                if existing:
                    restored, managed = adapter.inspect(tool, adapter.PREFIX, rpm.SYSTEM_BIN)
                    if not managed or restored.get("installedVersion") != before["installedVersion"]:
                        raise RecoveryNeeded("未能核实已恢复的工具版本")
            except Exception as recovery:
                raise RecoveryNeeded(f"恢复失败，请核对 {tool} 和 {rpm.STATE}/backups") from recovery
            raise ValueError(f"{tool} 切换失败，已恢复原安装状态") from error
        raise


@contextmanager
def hold_for_center(tool):
    """Exclude just the adopted package; revert only our change on failure."""
    config = rpm.DNF_CONFIG
    maintenance.directory(config.parent)
    rpm.trusted_file(config)
    original = config.read_bytes()
    desired = rpm.dnf_exclusion(original.decode(), tool).encode()
    with reversible_write(config, original, desired):
        yield


def apply_netbird(policy, task, recipe, before):
    import netbird

    tool = "netbird"
    path = rpm.marker_path(tool)
    original_marker = file_contents(path)
    if before["presence"] == "present":
        old = rpm.package_info(tool)
        netbird.verify_vendor(old)
        if old.identity != before["management"]["identity"] or old.digest != before["management"]["digest"]:
            raise ValueError("NetBird 原安装已变化")
        netbird.wait_ready("v" + old.version, timeout=10)
    else:
        old = None

    def confirm(package, require_connection=True, *, publish=True):
        invocation = netbird.wait_ready("v" + package.version, require_connection)
        if rpm.package_info(tool) != package:
            raise ValueError("NetBird RPM 与验收目标不符")
        # A rollback must still verify service health when the marker is
        # uncertain. Never adopt a concurrent edit as the new write baseline.
        if not publish:
            return
        if file_contents(path) != original_marker:
            raise RecoveryNeeded(f"NetBird 接管记录已变化，请核对 {path}")
        marker = {"identity": package.identity, "digest": package.digest, "invocation": invocation}
        desired = json.dumps(marker).encode()
        with reversible_write(path, original_marker, desired):
            if file_contents(path) != desired:
                raise ValueError("NetBird 接管记录写入后无法核实")

    if task["action"] == adoption.ADOPT:
        check_source(tool, policy, before)
        with hold_for_center(tool):
            confirm(old)
        return

    # NetBird carries the Agent's connection. Keep both packages on local disk
    # before touching its service and recover without contacting the Center.
    backup = save_backup(old) if old else None
    with tempfile.TemporaryDirectory(dir=rpm.STATE) as tmp:
        archive = Path(tmp) / "netbird.rpm"
        native.download(recipe["assets"][adapter.platform_key()], archive)
        candidate = rpm.verified_archive(tool, archive)
        netbird.verify_vendor(candidate)
        if "v" + candidate.version != task["targetVersion"]:
            raise ValueError("NetBird RPM 版本与发布目标不符")
        # The next switch must be recoverable without a configured vendor repo.
        archive = save_backup(candidate, archive)
        started = False

        def preflight():
            nonlocal started
            check_source(tool, policy, before)
            if old:
                netbird.wait_ready("v" + old.version, timeout=10)
            if file_contents(path) != original_marker:
                raise ValueError("NetBird 接管记录已变化，请重新检查")
            started = True

        with hold_for_center(tool):
            try:
                transaction(tool, old, candidate, archive, preflight)
                confirm(candidate, require_connection=old is not None)
            except Exception as error:
                if not started:
                    raise
                try:
                    restore_rpm(tool, old, backup, candidate)
                    if old:
                        rpm.command("/usr/bin/systemctl", "start", "netbird.service", timeout=60)
                        confirm(old, publish=not isinstance(error, RecoveryNeeded))
                    else:
                        netbird.require_fresh_host()
                except Exception as recovery:
                    raise RecoveryNeeded(f"NetBird 恢复未核实，请检查本机及 {rpm.STATE}/backups") from recovery
                if isinstance(error, RecoveryNeeded):
                    raise
                raise ValueError("NetBird 切换失败，已恢复原安装状态") from error


def apply(tool, policy, task, recipe):
    action = task["action"]
    if task["tool"] != tool or action not in adoption.WRITES or task.get("params") or task.get("values"):
        raise ValueError("接管任务的工具、动作或参数无效")
    adoption.validate_policy(tool, policy)
    version = task["targetVersion"]
    if policy["provider"] == "dnf":
        import netbird
        netbird.validate(recipe, version)
    else:
        native.validate(recipe, tool, version)
    ensure_directory(rpm.STATE)
    fd = os.open(rpm.STATE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        before = adoption.observe(tool, policy)
        status, reason = adoption.decide(task, before)
        if status == "skipped" and before.get("runningVersion") == version:
            return
        if status != "succeeded":
            raise ValueError(reason)
        adoption.require_idle(policy)
        if policy["provider"] == "dnf":
            apply_netbird(policy, task, recipe, before)
        else:
            apply_binary(tool, policy, task, recipe, before)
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
        raise ValueError("维护程序与执行器任务不一致")
    try:
        apply(tool, policy, task, json.loads((request / "payload").read_bytes()))
        return
    except adoption.Busy as error:
        status = "conflict" if task["action"] == "install" else "waiting-idle"
        reason = str(error)
    except RecoveryNeeded as error:
        status, reason = "unknown", str(error)
    except ValueError as error:
        status, reason = "failed", str(error)
    except Exception as error:
        status, reason = "failed", "维护步骤失败，请核对系统依赖、软件源、代理和执行器日志"
        print(type(error).__name__, file=sys.stderr)
    with (request / "result.json").open("x") as report:
        json.dump({"status": status, "summary": reason[:300]}, report, ensure_ascii=False)
    raise SystemExit(75 if status == "waiting-idle" else 1)
