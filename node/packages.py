"""Resolve and verify the two vendors' Linux npm package layouts."""
import base64
import hashlib
import json
import os
import shutil
import tarfile
import tempfile
import urllib.request

import native
from adapter import NATIVE_COMMANDS, TOOLS, numbers

REGISTRY = "https://registry.npmjs.org"
PLATFORMS = ("linux-x64", "linux-arm64")
MIB = 1024 * 1024


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch(url):
    return urllib.request.build_opener(NoRedirect()).open(url, timeout=60)


def metadata(name, tag):
    with fetch(f"{REGISTRY}/{name}/{tag}") as response:
        raw = response.read(2 * MIB + 1)
    if len(raw) > 2 * MIB:
        raise ValueError("npm metadata too large")
    doc = json.loads(raw)
    if doc["name"] != name or (tag != "latest" and doc["version"] != tag):
        raise ValueError("unexpected npm package identity")
    return doc


def package_spec(tool, version, platform):
    base = TOOLS[tool][0]
    if platform == "wrapper":
        return base, version
    if platform not in PLATFORMS:
        raise ValueError("unsupported platform")
    if tool == "codex-cli":
        return base, version + "-" + platform
    return base + "-" + platform, version


def archive_url(name, ver):
    return f"{REGISTRY}/{name}/-/{name.split('/')[1]}-{ver}.tgz"


def integrity(value):
    if not isinstance(value, str) or not value.startswith("sha512-"):
        raise ValueError("a SHA-512 npm integrity digest is required")
    raw = base64.b64decode(value[7:], validate=True)
    if len(raw) != 64:
        raise ValueError("invalid npm digest length")
    return raw


def validate(recipe, tool, version):
    if tool in NATIVE_COMMANDS:
        return native.validate(recipe, tool, version)
    numbers(version)
    if recipe.get("format") != 1 or (recipe.get("tool"), recipe.get("version")) != (tool, version):
        raise ValueError("release recipe does not match this task")
    if set(recipe["integrity"]) != {"wrapper", *PLATFORMS}:
        raise ValueError("incomplete platform coverage")
    for value in recipe["integrity"].values():
        integrity(value)


def resolve(tool, target="latest"):
    if tool in NATIVE_COMMANDS:
        return native.resolve(tool, target)
    if target != "latest":
        numbers(target)
    name, cmd, binary = TOOLS[tool]
    main = metadata(name, target.removeprefix("v"))
    ver = main["version"]
    numbers("v" + ver)
    if main["bin"].get(cmd) != binary or main.get("dependencies"):
        raise ValueError("unsupported wrapper layout")
    sums = {}
    for key in ("wrapper", *PLATFORMS):
        pkg, pv = package_spec(tool, ver, key)
        if key == "wrapper":
            doc = main
        else:
            dependency = pv if pkg != name else f"npm:{name}@{pv}"
            if main["optionalDependencies"].get(name + "-" + key) != dependency:
                raise ValueError(f"unrecognized platform dependency for {key}")
            doc = metadata(pkg, pv)
        if doc["dist"]["tarball"] != archive_url(pkg, pv) or doc.get("dependencies"):
            raise ValueError("unexpected registry tarball or transitive dependencies")
        sums[key] = doc["dist"]["integrity"]
    recipe = {"format": 1, "tool": tool, "version": "v" + ver, "integrity": sums}
    validate(recipe, tool, recipe["version"])
    return recipe


def unpack(stream, dest):
    # Archives have been authenticated. Accept only ordinary files in npm's
    # package/ tree and derive local permissions independently of tar metadata.
    total = 0
    with tarfile.open(fileobj=stream, mode="r|gz") as tar:
        for count, item in enumerate(tar):
            parts = item.name.rstrip("/").split("/")
            if count >= 20000 or parts[0] != "package" or any(p in ("", ".", "..") for p in parts):
                raise ValueError("invalid npm archive path or entry count")
            out = dest.joinpath(*parts[1:])
            if item.isdir():
                out.mkdir(mode=0o755, parents=True, exist_ok=True)
                continue
            if not item.isfile() or len(parts) < 2 or item.size < 0:
                raise ValueError("unsupported npm archive entry")
            total += item.size
            if total > 2 * 1024 * MIB:
                raise ValueError("expanded archive too large")
            out.parent.mkdir(parents=True, exist_ok=True)
            with out.open("xb") as disk:
                shutil.copyfileobj(tar.extractfile(item), disk, MIB)
                os.fchmod(disk.fileno(), 0o755 if item.mode & 0o111 else 0o644)
                os.fsync(disk.fileno())


def download_package(tool, recipe, key, dest):
    name, version = package_spec(tool, recipe["version"][1:], key)
    expected = integrity(recipe["integrity"][key])
    dest.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile(dir=dest.parent) as spool:
        digest = hashlib.sha512()
        with fetch(archive_url(name, version)) as http:
            while chunk := http.read(MIB):
                if spool.tell() + len(chunk) > 512 * MIB:
                    raise ValueError("compressed archive too large")
                digest.update(chunk)
                spool.write(chunk)
        if digest.digest() != expected:
            raise ValueError("npm tarball differs from signed SHA-512")
        spool.seek(0)
        unpack(spool, dest)
    meta = json.loads((dest / "package.json").read_bytes())
    if (meta.get("name"), meta.get("version")) != (name, version):
        raise ValueError("verified archive contains the wrong package")


def materialize(tool, recipe, key, dest):
    if tool in NATIVE_COMMANDS:
        return native.materialize(tool, recipe, key, dest)
    package, _, bin_path = TOOLS[tool]
    download_package(tool, recipe, "wrapper", dest)
    platform_dir = dest / "node_modules" / (package + "-" + key)
    if platform_dir.exists():
        raise ValueError("unexpected bundled platform dependency")
    download_package(tool, recipe, key, platform_dir)
    if tool == "claude-code":
        # Match the official postinstall's hard link without executing lifecycle scripts.
        binary = platform_dir / "claude"
        if not binary.is_file() or not os.access(binary, os.X_OK):
            raise ValueError("missing executable Claude platform binary")
        entry = dest / bin_path
        entry.unlink()
        os.link(binary, entry)
