#!/usr/bin/env bash
set -euo pipefail
dest=${1:?pass an empty output directory}
mkdir -p "$dest"
cd "$dest"
case "$(uname -m)" in
  x86_64) arch=amd64 ;;
  aarch64) arch=arm64 ;;
  *) exit 2 ;;
esac
version=v0.3.0
archive="pto-center-$version-linux-$arch.tar.gz"
base="https://github.com/pypto-tools/pto-center/releases/download/$version"
for file in "$archive" release.pem SHA256SUMS SHA256SUMS.sig; do
  curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' --retry 3 -o "$file" "$base/$file"
done
echo 'b478b3f94184c63e488b806c57dc589a40b8c125e83c34b9d82df4bacd04dfc6  release.pem' | sha256sum --check -
openssl pkeyutl -verify -pubin -inkey release.pem -rawin -in SHA256SUMS -sigfile SHA256SUMS.sig
awk -v asset="$archive" '$2 == asset {print $1 "  " asset}' SHA256SUMS | sha256sum --check --strict -
tar -xzf "$archive" bin/pto-center bin/pto-agent bin/pto-executor \
  deploy/pto-agent.service deploy/pto-executor.service deploy/pto-executor.socket deploy/pto-managed@.service
installer=https://raw.githubusercontent.com/pypto-tools/pto-center/101a3443c56db0d8f75d7dd8935cdc55bcb8452b/deploy/install-agent.py
curl --fail --silent --show-error --proto '=https' --retry 3 -o deploy/install-agent.py "$installer"
echo '6a7cd9e7a3aa3588ea452dcb74012466e38430362bb5f4508dd30628b8d69ac0  deploy/install-agent.py' | sha256sum --check -
