"""Reject newly added or changed executable, oversized, and denied-path Git blobs."""

import argparse
import hashlib
import os
import re
import signal
import subprocess
import sys

LIMIT = 5 * 1024 * 1024
ALLOWLIST = ".github/large-file-allowlist.txt"
CHECKER = ".github/scripts/check_committed_files.py"
MAGICS = (
    (b"\x7fELF", "ELF"),
    (b"MZ", "PE"),
    (b"\0asm", "WebAssembly"),
    *(
        (bytes.fromhex(magic), "Mach-O")
        for magic in (
            "feedface",
            "cefaedfe",
            "feedfacf",
            "cffaedfe",
            "cafebabe",
            "bebafeca",
            "cafebabf",
            "bfbafeca",
        )
    ),
)
DENIED_PATH_PREFIXES = (
    b"docs/ux/",
    b"proof/",
    b"docs/proof/",
    b"research/",
    b"release/security/reviews/",
    b"futureagi/tfc/temporal/tests/replay/",
)
DENIED_EXACT_PATHS = (b"tools/verify_dry_runs.sh",)


def denied_path_reason(path):
    for prefix in DENIED_PATH_PREFIXES:
        if path.startswith(prefix) or path == prefix.rstrip(b"/"):
            return f"denied internal path ({os.fsdecode(prefix)})"
    for denied in DENIED_EXACT_PATHS:
        if path == denied:
            return f"denied internal path ({os.fsdecode(denied)})"
    return None


def git(*args, **kwargs):
    return subprocess.check_output(["git", "--no-replace-objects", *args], **kwargs)


def commit(ref):
    return (
        git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
        .strip()
        .decode("ascii")
    )


def allowlist(ref):
    entry = git("ls-tree", "-z", ref, "--", ALLOWLIST)
    if not entry:
        return set()
    if not entry.startswith((b"100644 blob ", b"100755 blob ")):
        raise ValueError(f"{ALLOWLIST} must be a regular file")
    paths = set()
    for lineno, line in enumerate(git("show", f"{ref}:{ALLOWLIST}").split(b"\n"), 1):
        path, separator, reason = line.partition(b"\t")
        if not line.strip() or (line.startswith(b"#") and not separator):
            continue
        if not path or not reason.strip() or path in paths:
            raise ValueError(
                f"{ALLOWLIST}:{lineno}: expected a unique path and tab-separated reason"
            )
        paths.add(path)
    return paths


def present(ref, path):
    return bool(git("ls-tree", "-z", ref, "--", path))


def trusted_allowlist(base, head, bootstrap_sha256):
    """The target's allowlist, which a candidate cannot extend.

    The one exception is a target that predates this policy, with neither the
    checker nor an allowlist: it takes the candidate's allowlist only when its
    bytes are the reviewed ones (bootstrap_sha256). Any other bytes fail the
    check. Once the target carries either file, its own allowlist decides.
    """
    if bootstrap_sha256 is None or present(base, ALLOWLIST) or present(base, CHECKER):
        return allowlist(base)
    if not present(head, ALLOWLIST):
        return set()
    digest = hashlib.sha256(git("show", f"{head}:{ALLOWLIST}")).hexdigest()
    if digest != bootstrap_sha256:
        raise ValueError(
            f"{ALLOWLIST} is not the reviewed bootstrap allowlist (sha256 {digest})"
        )
    return allowlist(head)


def sha256_hex(value):
    if not re.fullmatch(r"[0-9a-f]{64}", value):
        raise argparse.ArgumentTypeError("expected a lowercase hex SHA-256")
    return value


def changed_blobs(merge_base, head):
    # Use the raw diff so the exact head object and filename arrive together.
    # A rename is an add at the new path: an old exemption must not follow it.
    # A type change is also a modified path (e.g. symlink to regular file).
    raw = git(
        "diff",
        "--raw",
        "-z",
        "--no-abbrev",
        "--no-renames",
        "--no-ext-diff",
        "--diff-filter=AMT",
        merge_base,
        head,
        "--",
    )
    fields = raw.split(b"\0")
    for header, path in zip(fields[:-1:2], fields[1:-1:2], strict=True):
        _, mode, _, oid, _ = header.split()
        if mode != b"160000":  # A submodule pointer is not a file blob.
            yield path, oid


def blob_sizes(oids):
    if not oids:
        return {}
    records = git("cat-file", "--batch-check", input=b"\n".join(oids) + b"\n")
    result = {}
    for record in records.splitlines():
        oid, kind, size = record.split()
        if kind != b"blob" or oid in result or not size.isdigit():
            raise ValueError("Invalid Git blob metadata for a changed file")
        result[oid] = int(size)
    if result.keys() != oids.keys():
        raise ValueError("Git did not report exactly the requested blobs")
    return result


def blob_magic(oid, size):
    # Stop after the magic even for an oversized blob. Never load or execute it.
    command = ["git", "--no-replace-objects", "cat-file", "blob", oid.decode("ascii")]
    with subprocess.Popen(command, stdout=subprocess.PIPE) as process:
        prefix = process.stdout.read(min(size, 4))
        process.stdout.close()
        if process.wait() not in (0, -signal.SIGPIPE) or len(prefix) != min(size, 4):
            raise ValueError(f"Cannot read Git blob {oid.decode('ascii')}")
    return next((kind for magic, kind in MAGICS if prefix.startswith(magic)), None)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base", required=True, help="Target commit; supplies the allowlist"
    )
    parser.add_argument(
        "--head", default="HEAD", help="Candidate commit (default: HEAD)"
    )
    parser.add_argument(
        "--bootstrap-allowlist-sha256",
        type=sha256_hex,
        help="Reviewed bytes of the candidate allowlist, used only for a target "
        "that has neither the checker nor an allowlist",
    )
    args = parser.parse_args(argv)
    try:
        base, head = commit(args.base), commit(args.head)
        bases = git("merge-base", "--all", base, head).splitlines()
        if len(bases) != 1:
            raise ValueError("Expected a unique merge base")
        allowed = trusted_allowlist(base, head, args.bootstrap_allowlist_sha256)
        allowlist(head)  # Validate proposed entries without granting exemptions.
        changes = list(changed_blobs(bases[0].decode("ascii"), head))
        oids = dict.fromkeys(oid for path, oid in changes if path not in allowed)
        sizes = blob_sizes(oids)
        kinds = {oid: blob_magic(oid, size) for oid, size in sizes.items()}
        failed = False
        for path, oid in changes:
            reasons = []
            denied = denied_path_reason(path)
            if denied:
                reasons.append(denied)
            if path not in allowed:
                size, kind = sizes[oid], kinds[oid]
                if kind:
                    reasons.append(kind)
                if size > LIMIT:
                    reasons.append(f"over {LIMIT} bytes")
            if reasons:
                failed = True
                if path in allowed:
                    print(f"{os.fsdecode(path)!r}: {'; '.join(reasons)}")
                else:
                    print(
                        f"{os.fsdecode(path)!r}: {sizes[oid]} bytes ({'; '.join(reasons)})"
                    )
        if failed:
            return 1
        print(
            f"Committed file check succeeded ({len(changes)} added or changed files)."
        )
        return 0
    except (subprocess.CalledProcessError, ValueError, KeyError, OSError) as exc:
        print(f"Committed file check could not run: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
