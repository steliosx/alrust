"""Propose an offline-reviewable diff for one exact public lock update.

No publication or license clearance. The reviewer must inspect changed sources
and bundled material even when retained notice bytes are unchanged.
"""
import collections
import difflib
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import tomllib
import urllib.request

REV = "374ceeb3c34a87f9515cfaf1b103e8b255608673"
BASE = "b298edece349eea50b3c1f2346e7654c5bde5be2"
TARGET = "x86_64-unknown-linux-gnu"
ROOT = "third_party/rust/"
UPDATES = {
    "pin-project-lite": ("0.2.17", "0.2.19"),
    "serde": ("1.0.229", "1.0.230"),
    "serde_core": ("1.0.229", "1.0.230"),
    "serde_derive": ("1.0.229", "1.0.230"),
    "serde_json": ("1.0.154", "1.0.157"),
}


def require(value, problem):
    if not value:
        raise ValueError(problem)


def encoded(obj):
    return (json.dumps(obj, sort_keys=True, indent=2) + "\n").encode()


def digest(data):
    return dict(bytes=len(data), sha256=hashlib.sha256(data).hexdigest())


def run(*cmd):
    return subprocess.check_output(cmd)


def registry(lock):
    return {p["name"] + "@" + p["version"]: p
            for p in tomllib.loads(lock.decode())["package"] if "source" in p}


def graph(locked, wanted):
    # Collect each role independently, including repeated proc-macro subtrees.
    cmd = ["cargo", "+1.100.0", "tree", "--locked", "-p", "alrust-server",
           "--target", TARGET, "--edges", "normal,build", "--no-dedupe",
           "--charset", "ascii", "--color", "never", "--format",
           "::node::{p}::flags::{f}::end::"]
    tree = run(*cmd).decode()
    features = collections.defaultdict(lambda: collections.defaultdict(set))
    stack = []
    for line in tree.splitlines():
        if not line.strip():
            continue
        if line.rstrip().endswith("[build-dependencies]"):
            level = line.index("[build-dependencies]") // 4
            stack = stack[:level + 1]
            require(len(stack) == level + 1, "unexpected build boundary")
            stack[level] = "host"
            continue
        # Frame data separately from the graph drawing. Validate every level.
        pad, found, values = line.partition("::node::")
        require(found and values.endswith("::end::"),
                "unframed row " + repr(line[:110]))
        require(len(pad) % 4 == 0 and set(pad) <= set(" |`-+"),
                "unexpected indentation " + repr(pad[:100]))
        depth = len(pad) // 4
        label, sep, flags = values.removesuffix("::end::").partition("::flags::")
        fields = label.split(maxsplit=2)
        require(sep and len(fields) >= 2 and fields[1].startswith("v"),
                "unrecognized package field " + repr(label[:85]))
        name, version = fields[0], fields[1][1:]
        hint = " " + fields[2] if len(fields) > 2 else ""
        require(depth <= len(stack), "discontinuous dependency depth")
        stack = stack[:depth]
        role = "host" if "proc-macro" in hint or "host" in stack else "target"
        stack.append(role)
        ident = name + "@" + version
        if ident in locked:
            features[ident][role].add(tuple(flags.split(",")) if flags else ())
        else:
            require(" (" in hint and name.startswith("alrust"), "unexpected local package")
    require(features.keys() == wanted.keys(), "selection changed")
    packages = []
    for ident, roles in sorted(features.items()):
        previous = wanted[ident]
        require(sorted(roles) == previous["resolved_roles"], ident + " role drift")
        current = {role: sorted(map(list, values)) for role, values in roles.items()}
        old = {role: sorted(map(list, set(map(tuple, values))))
               for role, values in previous["resolved_feature_sets"].items()}
        require(current == old, ident + " feature drift")
        packages.append(dict(id=ident, roles=sorted(roles), feature_sets=current))
    return dict(toolchain="1.100.0", package="alrust-server", features="default",
                edges="normal+build; proc-macro/build host propagation",
                target=TARGET, packages=packages)


def archive(name, version, lock):
    stem = name + "-" + version
    url = "https://static.crates.io/crates/" + name + "/" + stem + ".crate"
    with urllib.request.urlopen(url, timeout=35) as response:
        require(response.url == url, "unexpected archive redirect")
        data = response.read(16 * 1024 * 1024)
    require(digest(data)["sha256"] == lock["checksum"], "archive checksum mismatch")
    files = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        limit = 64 * 1024 * 1024
        for entry in tar:
            require(entry.name.startswith(stem + "/") and ".." not in entry.name.split("/"),
                    "invalid member")
            if entry.isdir():
                continue
            key = entry.name[len(stem) + 1:]
            limit -= entry.size
            require(entry.isfile() and key not in files and limit >= 0, "invalid archive")
            files[key] = tar.extractfile(entry).read()
    return dict(url=url, **digest(data)), files


def change(path, data):
    a, b = "a/" + path, "b/" + path
    return ("diff --git " + a + " " + b + "\n" +
            "".join(difflib.unified_diff(Path(path).read_text().splitlines(True),
                                         data.decode().splitlines(True), a, b)))


def main():
    require(os.getenv("GITHUB_ACTIONS") == "true", "hosted review only")
    require(run("git", "rev-parse", REV + "^").decode().strip() == BASE, "base drift")
    require(run("git", "diff", "--name-only", BASE, REV) == b"Cargo.lock\n", "scope drift")
    prior = run("git", "show", BASE + ":Cargo.lock")
    lock = Path("Cargo.lock").read_bytes()
    require(lock == run("git", "show", REV + ":Cargo.lock"), "unexpected lock")
    old, new = registry(prior), registry(lock)
    mapping = {n + "@" + a: n + "@" + b for n, (a, b) in UPDATES.items()}
    require(old.keys() - new.keys() == set(mapping) and
            new.keys() - old.keys() == set(mapping.values()), "unexpected resolution")
    manifest_path = ROOT + "manifest.json"
    manifest = json.loads(Path(manifest_path).read_bytes())
    require(digest(prior) == manifest["cargo_lock"], "baseline lock drift")
    for item in manifest["source_inputs"]:
        if item["path"] == "Cargo.lock":
            item.update(digest(lock))
        require(dict(path=item["path"], **digest(Path(item["path"]).read_bytes())) == item,
                "source inputs changed")
    targets = {mapping.get(p["id"], p["id"]): p for p in manifest["packages"]}
    selection = graph(new, targets)
    previous = dict(selection, packages=[])
    reverse = {b: a for a, b in mapping.items()}
    for row in selection["packages"]:
        previous["packages"].append(dict(row, id=reverse.get(row["id"], row["id"])))
    previous["packages"].sort(key=lambda item: item["id"])
    require(digest(encoded(previous)) == manifest["selection"]["static_graph_evidence"],
            "old graph binding failed")
    manifest["selection"]["static_graph_evidence"] = digest(encoded(selection))
    manifest.update(source_parent=REV, cargo_lock=digest(lock))
    patch, moved, report = [], {}, {}
    for ident, pkg in targets.items():
        require(pkg["archive"]["sha256"] == old[pkg["id"]]["checksum"], "old hash mismatch")
        if ident == pkg["id"]:
            require(new[ident] == old[ident], "unrelated package drift")
            continue
        name, version = ident.split("@")
        old_version = UPDATES[name][0]
        before, a = archive(name, old_version, old[pkg["id"]])
        after, b = archive(name, version, new[ident])
        require(before == pkg["archive"], "prior archive mismatch")
        meta = tomllib.loads(b["Cargo.toml"].decode())["package"]
        require((meta["name"], meta["version"], meta["license"]) ==
                (name, version, pkg["declared_license"]), "license or identity drift")
        changes = sorted(k for k in a.keys() | b.keys() if a.get(k) != b.get(k))
        report[name] = dict(before=before, after=after, review_changed_paths=changes,
                            added=sorted(b.keys() - a.keys()), removed=sorted(a.keys() - b.keys()))
        pkg.update(id=ident, archive=after)
        old_stem, new_stem = name + "-" + old_version, name + "-" + version
        require(len(pkg["texts"]) == 2, "review additional retained material")
        for text in pkg["texts"]:
            src = text["archive_member"]
            rel = src.removeprefix(old_stem + "/")
            source = ROOT + text["path"]
            require(rel in ("LICENSE-MIT", "LICENSE-APACHE") and
                    source == ROOT + "texts/" + src, "unexpected notice layout")
            require(a[rel] == b[rel] == Path(source).read_bytes() and
                    digest(b[rel])["sha256"] == text["sha256"], "notice changed")
            text["archive_member"] = new_stem + "/" + rel
            text["path"] = "texts/" + text["archive_member"]
            dest = ROOT + text["path"]
            moved[source] = dest
            patch.append(f"diff --git a/{source} b/{dest}\nsimilarity index 100%\n"
                         f"rename from {source}\nrename to {dest}\n")
    require(len(report) == 5 and len(moved) == 10, "incomplete update")
    doc = encoded(manifest)
    patch.append(change(manifest_path, doc))
    sums = ROOT + "SHA256SUMS"
    updated = {"Cargo.lock": digest(lock)["sha256"], manifest_path: digest(doc)["sha256"]}
    lines = []
    for line in Path(sums).read_text().splitlines():
        sha, path = line.split("  ", 1)
        new_path = moved.get(path, path)
        lines.append((new_path, updated.get(path, sha)))
    payload = "".join(h + "  " + p + "\n" for p, h in sorted(lines))
    patch.append(change(sums, payload.encode()))
    out = Path(os.environ["RUNNER_TEMP"]) / "candidate"
    out.mkdir()
    (out / "selection.json").write_bytes(encoded(selection))
    (out / "review.json").write_bytes(encoded(dict(revision=REV, packages=report,
        disposition="Needs independent legal-text, source-header and bundled material review")))
    (out / "notice.patch").write_bytes("".join(patch).encode())
    print("Candidate only. Five version changes and ten byte-identical notice renames.")


if __name__ == "__main__":
    main()
