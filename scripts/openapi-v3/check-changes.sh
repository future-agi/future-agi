#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
version=1.46.0
curl -fsSL --retry 3 "https://github.com/oasdiff/oasdiff/releases/download/v${version}/oasdiff_${version}_linux_amd64.tar.gz" -o "$tmp/oasdiff.tgz"
echo "f426537c8798109d096d2b72e63b02bfcc1de03f3b732c215032b872f76b39c9  $tmp/oasdiff.tgz" | sha256sum -c -
tar -xzf "$tmp/oasdiff.tgz" -C "$tmp" oasdiff
export PATH="$tmp:$PATH"
node --test scripts/openapi-v3/changes.test.mjs
node scripts/openapi-v3/changes.mjs "${1:-origin/dev}"
