#!/usr/bin/env bash
set -euo pipefail
dest=${1:?pass an empty output directory}
version=${2:?pass the verified platform release tag selected for this run}
[[ $version =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "Invalid platform release tag" >&2; exit 2; }
mkdir -p "$dest"
cd "$dest"
case "$(uname -m)" in
  x86_64) arch=amd64 ;;
  aarch64) arch=arm64 ;;
  *) exit 2 ;;
esac
archive="pto-center-$version-linux-$arch.tar.gz"
base="https://github.com/pypto-tools/pto-center/releases/download/$version"
for file in "$archive" release.pem SHA256SUMS SHA256SUMS.sig; do
  curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' --retry 3 -o "$file" "$base/$file"
done
echo 'b478b3f94184c63e488b806c57dc589a40b8c125e83c34b9d82df4bacd04dfc6  release.pem' | sha256sum --check -
openssl pkeyutl -verify -pubin -inkey release.pem -rawin -in SHA256SUMS -sigfile SHA256SUMS.sig
awk -v asset="$archive" '$2 == asset {print $1 "  " asset}' SHA256SUMS | sha256sum --check --strict -
tar -xzf "$archive" bin/pto-center bin/pto-agent bin/pto-executor --wildcards 'deploy/*'
test -f deploy/install-agent.py || { echo "Platform $version predates signed-maintenance packaging" >&2; exit 1; }
