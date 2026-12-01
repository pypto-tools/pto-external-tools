"""Official Linux release metadata and installable assets for non-npm tools."""
import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
import urllib.request

from adapter import NATIVE_COMMANDS, numbers, observed_version, tmux_version

ARCHES = {"linux-x64": "x86_64", "linux-arm64": "aarch64"}
REPOS = {"fish": "fish-shell/fish-shell", "tmux": "tmux/tmux-builds", "herdr": "herdrdev/herdr"}
AGY_FEED = "https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests"
ANACONDA = "https://repo.anaconda.com/miniconda/"
MIB = 1024 * 1024


def read_metadata(url):
    with urllib.request.urlopen(url, timeout=60) as response:
        raw = response.read(8 * MIB + 1)
    if len(raw) > 8 * MIB:
        raise ValueError("release metadata too large")
    return raw


def catalog_version(tool, upstream):
    if tool == "tmux":
        return tmux_version(upstream)
    if tool == "miniconda":
        base, build = upstream.split("-")
        major, minor, patch = numbers("v" + base)
        if not re.fullmatch(r"(?:0|[1-9][0-9]{0,2})", build):
            raise ValueError("unsupported Miniconda build")
        return f"v{major}.{minor}.{patch * 1000 + int(build)}"
    numbers("v" + upstream)
    return "v" + upstream


def github_asset(tool, upstream, key):
    arch = ARCHES[key]
    if tool == "fish":
        return upstream, f"fish-{upstream}-linux-{arch}.tar.xz"
    if tool == "tmux":
        arch = "arm64" if key == "linux-arm64" else arch
        return "v" + upstream, f"tmux-{upstream}-linux-{arch}.tar.gz"
    return "v" + upstream, "herdr-linux-" + arch


def miniconda_name(upstream, key):
    return f"Miniconda3-py313_{upstream}-Linux-{ARCHES[key]}.sh"


class InstallerIndex(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.cells = []
        self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.cells = []
        elif tag == "td":
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag == "td" and self.cell is not None:
            self.cells.append("".join(self.cell).strip())
            self.cell = None
        elif tag == "tr" and self.cells:
            self.rows.append(self.cells)


def miniconda_assets(target):
    index = InstallerIndex()
    index.feed(read_metadata(ANACONDA).decode())
    builds = {}
    for row in index.rows:
        name = row[0]
        match = re.fullmatch(r"Miniconda3-py313_([0-9.]+-[0-9]+)-Linux-(x86_64|aarch64)\.sh", name)
        if match:
            upstream, arch = match.groups()
            key = "linux-x64" if arch == "x86_64" else "linux-arm64"
            builds.setdefault(upstream, {})[key] = {"url": ANACONDA + name, "digest": row[-1]}
    upstream = max(builds, key=lambda v: numbers(catalog_version("miniconda", v))) if target == "latest" else target
    return upstream, builds[upstream]


def resolve(tool, target="latest"):
    target = target.removeprefix("v")
    assets = {}
    if tool in REPOS:
        ref = "latest"
        if target != "latest":
            catalog_version(tool, target)
            tag, _ = github_asset(tool, target, "linux-x64")
            ref = "tags/" + tag
        release = json.loads(read_metadata(f"https://api.github.com/repos/{REPOS[tool]}/releases/{ref}"))
        upstream = release["tag_name"].removeprefix("v")
        catalog_version(tool, upstream)
        for key in ARCHES:
            tag, name = github_asset(tool, upstream, key)
            if release["draft"] or release["prerelease"] or release["tag_name"] != tag:
                raise ValueError(f"unexpected release for {tool}")
            asset, = [a for a in release["assets"] if a["name"] == name]
            digest = asset["digest"]
            if not isinstance(digest, str) or not digest.startswith("sha256:"):
                raise ValueError(f"missing official SHA-256 for {name}")
            assets[key] = {"url": asset["browser_download_url"], "digest": digest[7:]}
    elif tool == "antigravity":
        versions = set()
        for key, arch in (("linux-x64", "amd64"), ("linux-arm64", "arm64")):
            doc = json.loads(read_metadata(f"{AGY_FEED}/linux_{arch}.json"))
            versions.add(doc["version"])
            assets[key] = {"url": doc["url"], "digest": doc["sha512"]}
        if len(versions) != 1:
            raise ValueError("Antigravity platform manifests describe different releases")
        upstream = versions.pop()
    elif tool == "miniconda":
        upstream, assets = miniconda_assets(target)
    else:
        raise ValueError("unknown native tool")
    if target != "latest" and upstream != target:
        raise ValueError(f"{tool}: requested upstream version is unavailable")
    recipe = {"format": 2, "tool": tool, "upstream": upstream, "version": catalog_version(tool, upstream), "assets": assets}
    validate(recipe, tool, recipe["version"])
    return recipe


def validate(recipe, tool, version):
    upstream = recipe["upstream"]
    numbers(version)
    if (recipe["format"], recipe["tool"], recipe["version"], catalog_version(tool, upstream)) != (2, tool, version, version):
        raise ValueError("native recipe identity mismatch")
    if set(recipe["assets"]) != set(ARCHES):
        raise ValueError("missing platform asset")
    for key, asset in recipe["assets"].items():
        url = asset["url"]
        if tool in REPOS:
            tag, name = github_asset(tool, upstream, key)
            expected = f"https://github.com/{REPOS[tool]}/releases/download/{tag}/{name}"
            valid_url = url == expected
        elif tool == "miniconda":
            valid_url = url == ANACONDA + miniconda_name(upstream, key)
        else:
            suffix = "linux-x64/cli_linux_x64" if key == "linux-x64" else "linux-arm/cli_linux_arm64"
            valid_url = re.fullmatch(r"https://storage\.googleapis\.com/antigravity-public/antigravity-cli/" +
                                     re.escape(upstream) + r"-[0-9]+/" + suffix + r"\.tar\.gz", url)
        size = 128 if tool == "antigravity" else 64
        if not valid_url or not re.fullmatch(rf"[a-f0-9]{{{size}}}", asset["digest"]):
            raise ValueError(f"unexpected {tool} asset for {key}")


def download(asset, output):
    digest = hashlib.sha512() if len(asset["digest"]) == 128 else hashlib.sha256()
    with urllib.request.urlopen(asset["url"], timeout=90) as response, output.open("xb") as f:
        while chunk := response.read(MIB):
            if f.tell() + len(chunk) > 512 * MIB:
                raise ValueError("native asset too large")
            digest.update(chunk)
            f.write(chunk)
    if digest.hexdigest() != asset["digest"]:
        raise ValueError("native asset digest mismatch")


def install_conda(archive, recipe, key, prefixes, entry):
    # Conda embeds its absolute prefix. Keep each base in place when switching
    # the public command, including across rollbacks and interrupted installs.
    prefixes.mkdir(mode=0o755, exist_ok=True)
    st = prefixes.lstat()
    if prefixes.is_symlink() or st.st_uid != os.geteuid() or st.st_mode & 0o022:
        raise ValueError("untrusted Miniconda prefix store")
    base = prefixes / recipe["version"]
    marker = base / ".pto-miniconda.json"
    digest = recipe["assets"][key]["digest"]
    if not marker.is_file():
        if base.exists():
            orphan = Path(tempfile.mkdtemp(prefix=".incomplete-", dir=prefixes))
            base.rename(orphan / "base")
        with tempfile.TemporaryDirectory() as home:
            subprocess.run(["/bin/bash", str(archive), "-b", "-p", str(base)], check=True,
                           cwd=home, env={"HOME": home, "PATH": "/usr/bin:/bin", "LANG": "C"})
        cli_version = observed_version("miniconda", base / "bin/conda")
        with tempfile.NamedTemporaryFile(mode="w", dir=base, delete=False) as f:
            json.dump({"version": recipe["version"], "digest": digest, "conda": cli_version}, f)
            os.fchmod(f.fileno(), 0o644)
        os.replace(f.name, marker)
    identity = json.loads(marker.read_bytes())
    if identity["digest"] != digest or identity["version"] != recipe["version"]:
        raise ValueError("existing Miniconda prefix differs from signed build")
    entry.symlink_to(base / "bin/conda")


def materialize(tool, recipe, key, dest):
    entry = dest / "bin" / NATIVE_COMMANDS[tool]
    entry.parent.mkdir(parents=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        # The Miniconda shell installer checks its own .sh suffix at startup.
        filename = miniconda_name(recipe["upstream"], key) if tool == "miniconda" else "download"
        archive = Path(tmp) / filename
        download(recipe["assets"][key], archive)
        if tool == "miniconda":
            install_conda(archive, recipe, key, dest.parent.parent / "miniconda-prefixes", entry)
        elif tool == "herdr":
            archive.rename(entry)
        else:
            name = "antigravity" if tool == "antigravity" else tool
            with tarfile.open(archive) as tar:
                member = tar.getmember(name)
                if not member.isfile() or member.size > 1024 * MIB:
                    raise ValueError("unexpected native binary in archive")
                with tar.extractfile(member) as stream, entry.open("xb") as f:
                    shutil.copyfileobj(stream, f, MIB)
        if tool != "miniconda":
            entry.chmod(0o755)
    (dest / ".pto-package.json").write_text(json.dumps({"name": tool, "version": recipe["version"][1:]}))
