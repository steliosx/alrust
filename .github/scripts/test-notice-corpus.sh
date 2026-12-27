#!/usr/bin/env bash
# Regression cases for check-notice-corpus.sh. Each case works on a private
# copy of the corpus in a scratch repository; the checkout is only read.
# The negative cases update the manifest and SHA256SUMS together, so the
# checksum and path checks accept them and only the required-attribution
# check can refuse them. No build, Docker or network.
set -euo pipefail

root=$(git rev-parse --show-toplevel)
work=$(mktemp -d -- "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/notice-cases.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT
passed=0 failed=0

# Copies the tracked files that the check reads into a new repository.
new_case() {
  dir=$work/$1
  git init -q -- "$dir"
  git -C "$root" ls-files -z -- third_party/rust .cargo/config.toml Cargo.lock \
    Cargo.toml rust-toolchain.toml 'crates/*/Cargo.toml' \
    .github/scripts/check-notice-corpus.sh >"$work/files"
  tar -C "$root" --null -T "$work/files" -cf "$work/files.tar"
  tar -C "$dir" -xf "$work/files.tar"
  git -C "$dir" add -A -f
}

# Applies one edit, then rewrites SHA256SUMS for the files that remain.
edit_case() {
  python3 -I - "$dir" "$1" <<'PY'
import hashlib
import json
import pathlib
import sys

root, action = pathlib.Path(sys.argv[1]), sys.argv[2]
corpus = root / "third_party/rust"
manifest = corpus / "manifest.json"
data = json.loads(manifest.read_text())
package = next(p for p in data["packages"] if p["id"].startswith("serde_json@"))
version = package["id"].partition("@")[2]
entry = next(t for t in package["texts"] if t["archive_member"].endswith("/src/lexical/mod.rs"))
excerpt = corpus / entry["path"]
if action == "drop-excerpt":
    excerpt.unlink()
    package["texts"].remove(entry)
elif action == "drop-copyright-line":
    lines = excerpt.read_bytes().splitlines(keepends=True)
    kept = b"".join(line for line in lines if b"copyright Alexander Huszagh" not in line)
    assert len(kept) < entry["bytes"]
    excerpt.write_bytes(kept)
    entry["bytes"] = len(kept)
    entry["line_end"] -= 1
    entry["sha256"] = hashlib.sha256(kept).hexdigest()
elif action == "bump-lock-only":
    lock = root / "Cargo.lock"
    old = f'name = "serde_json"\nversion = "{version}"\n'
    text = lock.read_text()
    assert text.count(old) == 1
    lock.write_text(text.replace(old, 'name = "serde_json"\nversion = "999.0.0"\n'))
else:
    sys.exit(f"unknown action {action}")
manifest.write_text(json.dumps(data, indent=2) + "\n")

sums = corpus / "SHA256SUMS"
paths = [line.split("  ", 1)[1] for line in sums.read_text().splitlines()]
sums.write_text("".join(
    f"{hashlib.sha256((root / p).read_bytes()).hexdigest()}  {p}\n"
    for p in paths if (root / p).exists()
))
PY
  git -C "$dir" add -A -f
}

# expect <pass|fail> <description>: a refusal counts only if the checksum and
# path checks accepted the copy and the attribution check gave the reason.
expect() {
  local rc=0 ok=no
  (cd -- "$dir" && .github/scripts/check-notice-corpus.sh) >"$work/out" 2>&1 || rc=$?
  if grep -q 'checksummed paths match$' "$work/out"; then
    if [[ $1 == pass && $rc -eq 0 ]]; then ok=yes; fi
    if [[ $1 == fail && $rc -ne 0 ]] \
      && grep -q '^notice corpus: required attribution missing: serde_json-' "$work/out"; then ok=yes; fi
  fi
  if [[ $ok == yes ]]; then
    passed=$((passed + 1)); echo "ok   $2 ($1)"
    grep '^notice corpus: ' "$work/out" | sed 's/^/       /'
  else
    failed=$((failed + 1)); echo "FAIL $2 (expected $1, exit $rc)"; cat -- "$work/out"
  fi
}

new_case unchanged
expect pass "unchanged corpus"

new_case excerpt
edit_case drop-excerpt
expect fail "excerpt, manifest entry and checksum removed together"

new_case line
edit_case drop-copyright-line
expect fail "copyright line cut, manifest and checksums updated"

new_case bump
edit_case bump-lock-only
expect fail "crate version changed without a new excerpt"

echo "passed $passed, failed $failed"
[[ $failed -eq 0 && $passed -eq 4 ]]
