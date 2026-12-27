#!/usr/bin/env bash
# R-NOTICE-1: read-only check of the Rust notice corpus (third_party/rust).
# SHA256SUMS binds the corpus to Cargo.lock, the Cargo manifests and the
# toolchain file. A change to any of them, or to the corpus, must fail here.
# Fix a failure by regenerating and reviewing the corpus, never by editing
# SHA256SUMS alone. This script writes nothing in the checkout and needs no
# build, Docker or network.
set -euo pipefail

# A separate assignment so that a failing rev-parse stops the script.
root=$(git rev-parse --show-toplevel)
cd -- "$root"
sums=third_party/rust/SHA256SUMS
work=$(mktemp -d -- "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/notice-corpus.XXXXXXXX")
trap 'rm -rf -- "$work"' EXIT

# 1. Every listed file matches its checksum; a malformed line fails (--strict).
sha256sum --check --strict --quiet -- "$sums"

# 2. The listed paths must be exactly the tracked corpus files (except
#    SHA256SUMS itself) plus these build inputs. The input list is fixed here,
#    never derived from SHA256SUMS. Missing, extra or duplicate rows fail.
#    Each producer runs in the foreground so that its failure stops the script.
git ls-files -- third_party/rust >"$work/tracked"
grep -vxF -- "$sums" "$work/tracked" >"$work/corpus"
cat -- "$work/corpus" - >"$work/expected-unsorted" <<'INPUTS'
.cargo/config.toml
Cargo.lock
Cargo.toml
rust-toolchain.toml
crates/alrust-api/Cargo.toml
crates/alrust-domain/Cargo.toml
crates/alrust-engine/Cargo.toml
crates/alrust-receivers/Cargo.toml
crates/alrust-server/Cargo.toml
crates/alrust-store-pg/Cargo.toml
INPUTS
LC_ALL=C sort -- "$work/expected-unsorted" >"$work/expected"
sed -E 's/^[0-9a-f]{64}  //' -- "$sums" >"$work/listed-unsorted"
LC_ALL=C sort -- "$work/listed-unsorted" >"$work/listed"
diff -- "$work/expected" "$work/listed"
echo "notice corpus: $(wc -l <"$work/listed") checksummed paths match"

# 3. Attributions that must stay in the corpus. Steps 1 and 2 only prove that
#    the corpus agrees with itself, so dropping a notice together with its
#    manifest entry and checksum would pass them. This list is fixed here for
#    that reason: never derive it from the corpus. For every version of the
#    crate in Cargo.lock, the manifest must name a tracked excerpt of the
#    source member that still holds each phrase. If an update removes the
#    member upstream, review the new source and then change the row.
python3 -I - "$work/corpus" <<'PY'
import hashlib
import json
import sys
import tomllib

REQUIRED = [
    (
        "serde_json",
        "src/lexical/mod.rs",
        (
            b"derived from the `lexical` crate by @Alexhuszagh",
            b"copyright Alexander Huszagh",
        ),
    ),
]

with open(sys.argv[1], encoding="utf-8") as f:
    tracked = set(f.read().splitlines())
with open("Cargo.lock", "rb") as f:
    locked = tomllib.load(f)["package"]
with open("third_party/rust/manifest.json", encoding="utf-8") as f:
    packages = json.load(f)["packages"]


def retained(crate, version, member, phrases):
    for package in packages:
        if package["id"] != f"{crate}@{version}":
            continue
        for text in package["texts"]:
            path = "third_party/rust/" + text["path"]
            if text["archive_member"] != f"{crate}-{version}/{member}" or path not in tracked:
                continue
            with open(path, "rb") as f:
                data = f.read()
            if hashlib.sha256(data).hexdigest() == text["sha256"] and all(p in data for p in phrases):
                return True
    return False


missing = []
for crate, member, phrases in REQUIRED:
    versions = [p["version"] for p in locked if p["name"] == crate]
    if not versions:
        missing.append(f"{crate} is not in Cargo.lock; review its row")
    for version in versions:
        if not retained(crate, version, member, phrases):
            missing.append(f"{crate}-{version}/{member}")
for item in missing:
    print(f"notice corpus: required attribution missing: {item}", file=sys.stderr)
if missing:
    sys.exit(1)
print(f"notice corpus: {len(REQUIRED)} required attribution(s) retained")
PY
