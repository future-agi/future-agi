"""Check the paths, sizes, file types and added text of committed files."""

import argparse
import codecs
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
# Reviewed text exceptions use the same path<TAB>reason format as size
# exceptions. Keep them separate so a guide never gets a binary exemption.
TEXT_ALLOWLIST = ".github/committed-text-allowlist.txt"
GENERATED_DOCS = b"agentcc-gateway/catalog/connectors/dist/emit/docs/"
TEST_OR_FIXTURE = re.compile(
    rb"(?:^|/)(?:(?:tests?|__tests__|fixtures?|__fixtures__|testdata|specs?|e2e)/"
    rb"|(?:test[_-][^/]+|conftest|tests?|[^/]+[_.-](?:tests?|spec|fixture))"
    rb"\.(?:py|go|[cm]?[jt]sx?|rb|rs|java|kt|sh)$)",
    re.IGNORECASE,
)
PLANNING_DOC = re.compile(
    rb"(?:^|/)(?:docs?|api_contracts|contracts)/(?:[^/]+/)*"
    rb"(?:[^/]*handoff[^/]*|batch[^/]*-notes|[^/]*-integration-changes)\.md$",
    re.IGNORECASE,
)
BOOKING_LINK = re.compile(
    rb"(?<![\w.-])(?:www\.)?(?:meetings\.hubspot\.(?:com|eu)|calendly\.com|"
    rb"cal\.com|savvycal\.com|tidycal\.com|calendar\.app\.google|"
    rb"calendar\.google\.com/calendar/(?:u/\d+/)?appointments/schedules|"
    rb"scheduler\.zoom\.us|zcal\.co|bookings\.office\.com)/"
    rb"(?!(?:docs|api)(?:[/?#\s]|$))[\w%-]",
    re.IGNORECASE,
)
HOST = re.compile(
    rb"(?<![\w.-])(?:[a-z0-9-]+\.)+[a-z]{2,}(?![\w-]|\.\w)",
    re.IGNORECASE,
)
PORT = re.compile(rb":\d+\b")
LOCAL_SUFFIXES = (b".internal", b".corp", b".lan", b".intranet", b".svc.cluster.local")
HOST_HINTS = (*LOCAL_SUFFIXES, b"stag", b"stg", b"preprod")
STAGING_HOST = re.compile(
    rb"(?:^|[.-])(?:stage|staging|stg|preprod)(?:-[a-z0-9-]+)?\.[a-z0-9-]+\.",
    re.IGNORECASE,
)
MAILBOX = re.compile(
    rb"(?<![\w.+-])([\w.+-]{1,64})@(?:(?:futureagi|gmail|googlemail|yahoo|"
    rb"outlook|hotmail|live|icloud|me|aol|protonmail|fastmail|gmx)\.com|"
    rb"proton\.me|pm\.me)(?![\w-]|\.\w)",
    re.IGNORECASE,
)
SHARED_MAILBOXES = {
    b"admin",
    b"billing",
    b"contact",
    b"git",
    b"hello",
    b"help",
    b"info",
    b"legal",
    b"no-reply",
    b"noreply",
    b"privacy",
    b"sales",
    b"security",
    b"support",
    b"team",
}
EXAMPLE_DOMAIN = re.compile(
    rb"(?:^|\.)(?:example\.(?:org|com|net)|example|test|invalid|localhost)$",
    re.IGNORECASE,
)
HUNK = re.compile(rb"@@ -\d+(?:,\d+)? \+(\d+)")


def has_host_reference(line):
    if b":" not in line and b"@" not in line:
        return False
    lower = line.lower()
    if not any(hint in lower for hint in HOST_HINTS):
        return False
    for match in HOST.finditer(lower):
        prefixed = lower.endswith((b"://", b"@"), 0, match.start())
        if not prefixed and not PORT.match(lower, match.end()):
            continue
        host = match[0]
        if host in (b"host.docker.internal", b"metadata.google.internal"):
            continue
        if host.endswith(b".gserviceaccount.com") or EXAMPLE_DOMAIN.search(host):
            continue
        if host.endswith(LOCAL_SUFFIXES) or STAGING_HOST.search(host):
            return True
    return False


def added_text_findings(line):
    if b"." not in line:
        return
    if b"/" in line and BOOKING_LINK.search(line):
        yield True, "use a shared contact link"
    if has_host_reference(line):
        yield False, "use an example host"
    if b"@" in line:
        for mailbox in MAILBOX.findall(line):
            if mailbox.lower() not in SHARED_MAILBOXES:
                yield False, "use an example address"
                break


def added_text_failed(merge_base, head, allowed):
    # Stream committed additions only. A distinct marker keeps lines starting
    # with plus signs separate from Git's filename headers.
    command = [
        "git",
        "--no-replace-objects",
        "diff",
        "--no-renames",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
        "--no-prefix",
        "--unified=0",
        "--diff-filter=AMT",
        "--output-indicator-new=>",
        merge_base,
        head,
        "--",
    ]
    failed = False
    path = None
    number = 0
    reported = set()
    with subprocess.Popen(command, stdout=subprocess.PIPE) as process:
        for line in process.stdout:
            if line.startswith(b"+++ "):
                # Git quotes unusual path bytes and appends a tab after spaces.
                path = line[4:].rstrip(b"\t\n")
                if path.startswith(b'"'):
                    path = codecs.escape_decode(path[1:-1])[0]
                if (
                    path in allowed
                    or path.startswith(GENERATED_DOCS)
                    or TEST_OR_FIXTURE.search(path)
                ):
                    path = None
                reported.clear()
            elif path is not None:
                if hunk := HUNK.match(line):
                    number = int(hunk[1])
                elif line.startswith(b">"):
                    # Report the first location per rule without echoing values.
                    # A warning must never hide a later booking link.
                    for blocking, reason in added_text_findings(line[1:]):
                        if reason in reported:
                            continue
                        reported.add(reason)
                        failed |= blocking
                        level = "error" if blocking else "warning"
                        print(f"{level}: {os.fsdecode(path)!r}:{number}: {reason}")
                    number += 1
                elif line.startswith(b" "):
                    number += 1
        if process.wait():
            raise ValueError("Cannot inspect added text")
    return failed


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


def allowlist(ref, filename=ALLOWLIST):
    entry = git("ls-tree", "-z", ref, "--", filename)
    if not entry:
        return set()
    if not entry.startswith((b"100644 blob ", b"100755 blob ")):
        raise ValueError(f"{filename} must be a regular file")
    paths = set()
    for lineno, line in enumerate(git("show", f"{ref}:{filename}").split(b"\n"), 1):
        path, separator, reason = line.partition(b"\t")
        if not line.strip() or (line.startswith(b"#") and not separator):
            continue
        if not path or not reason.strip() or path in paths:
            raise ValueError(
                f"{filename}:{lineno}: expected a unique path and tab-separated reason"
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
        _, mode, _, oid, status = header.split()
        if mode != b"160000":  # A submodule pointer is not a file blob.
            yield path, oid, status != b"M"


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
        text_allowed = allowlist(base, TEXT_ALLOWLIST)
        allowlist(head, TEXT_ALLOWLIST)
        merge_base = bases[0].decode("ascii")
        changes = list(changed_blobs(merge_base, head))
        oids = dict.fromkeys(oid for path, oid, _ in changes if path not in allowed)
        sizes = blob_sizes(oids)
        kinds = {oid: blob_magic(oid, size) for oid, size in sizes.items()}
        failed = False
        for path, oid, new_path in changes:
            reasons = []
            denied = denied_path_reason(path)
            if denied:
                reasons.append(denied)
            if (
                new_path
                and path not in text_allowed
                and not path.startswith(GENERATED_DOCS)
                and PLANNING_DOC.search(path)
            ):
                reasons.append("planning document")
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
        if added_text_failed(merge_base, head, text_allowed) or failed:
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
