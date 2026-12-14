#!/usr/bin/env python3
"""Package scan of each release image: a report per image, before its tags move.

Runs the scanner (pinned by digest, below) on one single-architecture image,
or reads a report it saved, and counts the CRITICAL and HIGH findings in the
image's OS and language packages. A finding is "fixable" when the scanner
names a fixed version. Findings that a release statement (OpenVEX) marks
not_affected or fixed are left out of the counts and listed as suppressed.

  # The per-arch leg of build-image-multiarch.yml, before `publish`:
  scripts/image_scan.py check --mode report \\
      --ref docker.io/futureagi/future-agi@sha256:<digest> \\
      --statements-lock deploy/release-statements.lock --out "$RUNNER_TEMP/image-scan"

  # A report saved earlier, with a local statements file:
  scripts/image_scan.py check --mode report --json scan.json --vex statements.json

  # One table for every image of a release run (release-images.yml):
  scripts/image_scan.py summarize "$RUNNER_TEMP/image-scan"

Modes. `report` (every release image today) never fails: a fixable finding,
a scan that could not run, a missing statements pin and a statements document
that cannot be fetched or verified are all warnings, and the image is
reported without suppression. `enforce` (turned on in a later release, once
the statement baseline is reviewed) fails on a fixable CRITICAL and fails
closed when the scan or the pinned statements are unavailable. `off` skips.

Release statements. deploy/release-statements.lock pins one signed OpenVEX
document: `ref` (an OCI reference with its sha256 digest), and the keyless
signer `identity` and `issuer` it must verify against. With a pin, `check`
runs `cosign verify` on that exact digest, then `oras pull`s it; nothing else
is read. An empty `ref` means no statements are published yet.

Every suppressing statement must carry `review_by` (YYYY-MM-DD) no more than
90 days ahead; once that date has passed, or if the date is missing or invalid,
it suppresses nothing. A statement whose products name images (pkg:docker/...
or pkg:oci/...) applies to those images only; a package named as the product
itself applies to any image that has it.

Exit codes: 0 passed, report or off mode; 1 a fixable CRITICAL in enforce
mode; 2 enforce mode could not scan, or the pinned statements are missing or
fail to verify.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs

# The scanner, v0.76.2, multi-arch index digest (linux/amd64 and linux/arm64).
SCANNER_IMAGE = (
    "ghcr.io/aquasecurity/trivy:0.76.2"
    "@sha256:8f6bb947dbc528902e11f2f5be52f7b519f6a39d5d148f41166f2040499768fb"
)
# Tried in order when the default database download fails (rate limits).
SCANNER_DB_MIRRORS = (
    "ghcr.io/aquasecurity/trivy-db:2",
    "mirror.gcr.io/aquasec/trivy-db:2",
)
SEVERITIES = ("CRITICAL", "HIGH")
MODES = ("enforce", "report", "off")
SUPPRESSING = {"not_affected", "fixed"}
LOCK_KEYS = {"ref", "identity", "issuer"}
REF_RE = re.compile(
    r"^[a-z0-9-]+(\.[a-z0-9-]+)+(:[0-9]+)?(/[a-z0-9._-]+)+"
    r"(:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?@sha256:[0-9a-f]{64}$"
)
IDENTITY_RE = re.compile(
    r"^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/\.github/workflows/"
    r"[A-Za-z0-9_.-]+\.ya?ml@refs/(heads|tags)/[A-Za-z0-9_./-]+$"
)
ISSUER_RE = re.compile(r"^https://[A-Za-z0-9.-]+(/[A-Za-z0-9._~/-]*)?$")
TOOL_TIMEOUT = 300  # seconds, cosign verify and oras pull each
# Seconds for all scanner attempts together. The workflow step allows 30
# minutes, so a slow registry or database mirror ends in a reported "scan
# could not run" instead of a cancelled step.
SCAN_BUDGET = 25 * 60


class StatementsError(Exception):
    """The pinned statements could not be read, fetched or verified."""


@dataclass(frozen=True)
class Finding:
    id: str
    severity: str
    package: str
    installed: str
    fixed: str
    target: str
    purl: str

    @property
    def fixable(self) -> bool:
        return bool(self.fixed)


@dataclass(frozen=True)
class Lock:
    ref: str
    identity: str
    issuer: str


@dataclass(frozen=True)
class Suppression:
    vuln_ids: frozenset[str]
    packages: frozenset[str]  # purls without version; empty = any package
    images: frozenset[str]  # repository names; empty = any image


@dataclass
class Result:
    label: str
    mode: str
    image: str = ""
    scanned: bool = False
    statements: str = "none"
    kept: list[Finding] = field(default_factory=list)
    dropped: list[Finding] = field(default_factory=list)
    expired: int = 0
    invalid_statements: int = 0
    problems: list[str] = field(default_factory=list)

    def count(self, severity: str, fixable: bool) -> int:
        return sum(
            1 for f in self.kept if f.severity == severity and f.fixable == fixable
        )

    def suppressed(self, severity: str) -> int:
        return sum(1 for f in self.dropped if f.severity == severity)

    def as_json(self) -> dict:
        return {
            "label": self.label,
            "image": self.image,
            "mode": self.mode,
            "scanned": self.scanned,
            "statements": self.statements,
            "expired_statements": self.expired,
            "invalid_statements": self.invalid_statements,
            "problems": self.problems,
            "counts": {
                severity: {
                    "fixable": self.count(severity, True),
                    "not_fixable": self.count(severity, False),
                    "suppressed": self.suppressed(severity),
                }
                for severity in SEVERITIES
            },
            "fixable": [
                {
                    "severity": f.severity,
                    "package": f.package,
                    "installed": f.installed,
                    "fixed": f.fixed,
                    "id": f.id,
                    "target": f.target,
                }
                for f in sorted_fixable(self.kept)
            ],
        }


# ------------------------------------------------------------------ parsing


def findings(report: dict) -> list[Finding]:
    """CRITICAL and HIGH findings of a scanner JSON report, one per package hit."""
    out: list[Finding] = []
    for result in report.get("Results") or []:
        for vuln in result.get("Vulnerabilities") or []:
            severity = str(vuln.get("Severity", "")).upper()
            if severity not in SEVERITIES:
                continue
            out.append(
                Finding(
                    id=str(vuln.get("VulnerabilityID", "")),
                    severity=severity,
                    package=str(vuln.get("PkgName", "")),
                    installed=str(vuln.get("InstalledVersion", "")),
                    fixed=str(vuln.get("FixedVersion") or ""),
                    target=str(vuln.get("PkgPath") or result.get("Target", "")),
                    purl=str((vuln.get("PkgIdentifier") or {}).get("PURL", "")),
                )
            )
    return out


def sorted_fixable(items: list[Finding]) -> list[Finding]:
    return sorted(
        (f for f in items if f.fixable),
        key=lambda f: (SEVERITIES.index(f.severity), f.package, f.id),
    )


def _purl_name(purl: str) -> str:
    """pkg:type/namespace/name@version?qualifiers -> pkg:type/namespace/name."""
    return purl.split("#", 1)[0].split("?", 1)[0].split("@", 1)[0]


def repository_name(ref: str) -> str:
    """docker.io/futureagi/future-agi:v1@sha256:... -> futureagi/future-agi."""
    name = ref.split("@", 1)[0]
    last = name.rsplit("/", 1)[-1]
    if ":" in last:
        name = name[: len(name) - len(last)] + last.split(":", 1)[0]
    parts = name.split("/")
    has_registry = len(parts) > 1 and (
        "." in parts[0] or ":" in parts[0] or parts[0] == "localhost"
    )
    if has_registry:
        parts = parts[1:]
    if len(parts) == 1:
        parts = ["library", *parts]
    return "/".join(parts)


def _image_of(purl: str) -> str | None:
    """The repository an image purl names, or None when it is not an image."""
    if purl.startswith("pkg:docker/"):
        return repository_name(_purl_name(purl)[len("pkg:docker/") :])
    if purl.startswith("pkg:oci/"):
        query = purl.split("#", 1)[0].split("?", 1)
        url = (
            parse_qs(query[1]).get("repository_url", [""])[0]
            if len(query) > 1
            else ""
        )
        return repository_name(url) if url else _purl_name(purl)[len("pkg:oci/") :]
    return None


def _review_by(statement: dict) -> dt.date:
    value = statement.get("review_by")
    if not isinstance(value, str) or not value:
        raise ValueError("review_by is required")
    return dt.date.fromisoformat(value)


def suppressions(
    document: dict, today: dt.date
) -> tuple[list[Suppression], int, int]:
    """Suppressing statements with a current review date, expired count,
    and invalid or overlong review-date count."""
    out: list[Suppression] = []
    expired = invalid = 0
    for statement in document.get("statements") or []:
        if statement.get("status") not in SUPPRESSING:
            continue
        try:
            review_by = _review_by(statement)
        except ValueError:
            invalid += 1
            continue
        if review_by < today:
            expired += 1
            continue
        if review_by > today + dt.timedelta(days=90):
            invalid += 1
            continue
        vuln = statement.get("vulnerability") or {}
        names = {vuln.get("name"), vuln.get("@id"), *(vuln.get("aliases") or [])}
        packages: set[str] = set()
        images: set[str] = set()
        for product in statement.get("products") or []:
            purl = str(product.get("@id", ""))
            image = _image_of(purl)
            if image is not None:
                images.add(image)
                packages |= {
                    _purl_name(str(sub.get("@id", "")))
                    for sub in product.get("subcomponents") or []
                    if sub.get("@id")
                }
            elif purl.startswith("pkg:"):
                # A package named as the product itself (the scanner's library form).
                packages.add(_purl_name(purl))
        ids = frozenset(str(n) for n in names if n)
        if ids:
            out.append(Suppression(ids, frozenset(packages), frozenset(images)))
    return out, expired, invalid


def split_suppressed(
    items: list[Finding], rules: list[Suppression], image: str = ""
) -> tuple[list[Finding], list[Finding]]:
    kept: list[Finding] = []
    dropped: list[Finding] = []
    for finding in items:
        hit = any(
            finding.id in rule.vuln_ids
            and (not rule.packages or _purl_name(finding.purl) in rule.packages)
            and (not rule.images or image in rule.images)
            for rule in rules
        )
        (dropped if hit else kept).append(finding)
    return kept, dropped


# ------------------------------------------------------------------ statements


def read_lock(path: Path) -> Lock | None:
    """The pin in deploy/release-statements.lock, or None when nothing is pinned."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise StatementsError(f"{path}: {exc}") from exc
    unknown = set(data) - LOCK_KEYS
    if unknown:
        raise StatementsError(f"{path}: unknown keys {sorted(unknown)}")
    values = {key: data.get(key, "") for key in LOCK_KEYS}
    if not all(isinstance(v, str) for v in values.values()):
        raise StatementsError(f"{path}: ref, identity and issuer must be strings")
    if not values["ref"]:
        return None
    lock = Lock(values["ref"], values["identity"], values["issuer"])
    if not REF_RE.fullmatch(lock.ref):
        raise StatementsError(
            f"{path}: ref must be <registry>/<name>[:tag]@sha256:<digest>"
        )
    if not IDENTITY_RE.fullmatch(lock.identity):
        raise StatementsError(
            f"{path}: identity must be the signing workflow's exact URL"
            " (https://github.com/<owner>/<repo>/.github/workflows/<file>@refs/...)"
        )
    if not ISSUER_RE.fullmatch(lock.issuer):
        raise StatementsError(f"{path}: issuer must be an https URL")
    return lock


def _tool(name: str, args: list[str]) -> None:
    if shutil.which(name) is None:
        raise StatementsError(f"{name} is not installed")
    try:
        proc = subprocess.run(
            [name, *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=TOOL_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        raise StatementsError(f"{name} timed out") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[-500:]
        raise StatementsError(f"{name} {args[0]} failed: {detail}")


def validate_statements(document: object) -> dict:
    """Reject malformed documents before treating them as suppression input."""
    if not isinstance(document, dict) or not isinstance(
        document.get("statements"), list
    ):
        raise StatementsError("not an OpenVEX document with a statements array")
    for statement in document["statements"]:
        if not isinstance(statement, dict):
            raise StatementsError("OpenVEX statements must be objects")
        products = statement.get("products", [])
        if not isinstance(products, list) or any(
            not isinstance(product, dict) for product in products
        ):
            raise StatementsError("OpenVEX statement products must be objects")
        for product in products:
            subcomponents = product.get("subcomponents", [])
            if not isinstance(subcomponents, list) or any(
                not isinstance(item, dict) for item in subcomponents
            ):
                raise StatementsError("OpenVEX subcomponents must be objects")
        vulnerability = statement.get("vulnerability", {})
        if not isinstance(vulnerability, dict):
            raise StatementsError("OpenVEX vulnerability must be an object")
    return document


def fetch_statements(lock: Lock, workdir: Path) -> dict:
    """Verify the pinned document's keyless signature, then pull it."""
    _tool(
        "cosign",
        [
            "verify",
            "--certificate-identity",
            lock.identity,
            "--certificate-oidc-issuer",
            lock.issuer,
            lock.ref,
        ],
    )
    out = workdir / "release-statements"
    out.mkdir(parents=True, exist_ok=True)
    _tool("oras", ["pull", lock.ref, "--output", str(out)])
    files = sorted(out.rglob("*.json"))
    if len(files) != 1:
        raise StatementsError(f"{lock.ref} holds {len(files)} JSON files, expected 1")
    try:
        document = json.loads(files[0].read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise StatementsError(f"{lock.ref}: {exc}") from exc
    try:
        return validate_statements(document)
    except StatementsError as exc:
        raise StatementsError(f"{lock.ref}: {exc}") from exc


def load_statements(args: argparse.Namespace, result: Result) -> dict | None:
    """The statements document for this scan; problems go to result.problems."""
    if args.vex:
        try:
            document = json.loads(Path(args.vex).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            result.problems.append(f"statements file {args.vex}: {exc}")
            result.statements = "unavailable"
            return None
        try:
            document = validate_statements(document)
        except StatementsError as exc:
            result.problems.append(f"statements file {args.vex}: {exc}")
            result.statements = "unavailable"
            return None
        result.statements = f"file {args.vex}"
        return document
    if not args.statements_lock:
        return None
    lock_path = Path(args.statements_lock)
    try:
        lock = read_lock(lock_path)
        if lock is None:
            result.problems.append(
                f"no release statements pinned in {lock_path}; "
                "reported without suppression"
            )
            return None
        with tempfile.TemporaryDirectory() as tmp:
            document = fetch_statements(lock, Path(tmp))
    except StatementsError as exc:
        result.problems.append(
            f"release statements unavailable ({exc}); reported without suppression"
        )
        result.statements = "unavailable"
        return None
    result.statements = f"pinned {lock.ref}"
    return document


# ------------------------------------------------------------------ scanning


def run_scanner(ref: str, attempts: int = 3, budget: float = SCAN_BUDGET) -> dict:
    """Scanner JSON for `ref`, retrying the database download, then mirrors,
    within `budget` seconds for all attempts together.

    Statements are applied by this script, not by the scanner, so the summary
    can count what a statement suppressed."""
    deadline = time.monotonic() + budget
    cache = Path(os.environ.get("TRIVY_CACHE_DIR", Path.home() / ".cache" / "trivy"))
    cache.mkdir(parents=True, exist_ok=True)
    base = [
        "docker", "run", "--rm",
        "-v", "/var/run/docker.sock:/var/run/docker.sock",
        "-v", f"{cache}:/root/.cache/trivy",
    ]  # fmt: skip
    args = [
        "image", "--quiet", "--scanners", "vuln",
        "--severity", ",".join(SEVERITIES), "--format", "json", "--timeout", "20m",
    ]  # fmt: skip
    db_options: list[list[str]] = [[]] * attempts + [
        ["--db-repository", mirror] for mirror in SCANNER_DB_MIRRORS
    ]
    last = ""
    for number, extra in enumerate(db_options):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            last = f"gave up after {budget:.0f}s; {last}"
            break
        name = f"image-scan-{os.getpid()}-{number}"
        try:
            proc = subprocess.run(
                [*base, "--name", name, SCANNER_IMAGE, *args, *extra, ref],
                capture_output=True,
                text=True,
                check=False,
                timeout=remaining,
            )
        except subprocess.TimeoutExpired:
            # Killing the client leaves the container running; stop it too.
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    ["docker", "rm", "--force", name],
                    capture_output=True,
                    check=False,
                    timeout=60,
                )
            last = f"scanner timed out after {budget:.0f}s"
            break
        if proc.returncode == 0:
            return json.loads(proc.stdout)
        last = (proc.stderr or proc.stdout).strip()[-2000:]
        print(f"::warning::scan attempt {number + 1} failed: {last[-300:]}")
        if number + 1 < attempts:
            time.sleep(min(30, 5 * (number + 1)))
    raise RuntimeError(f"could not scan {ref}: {last}")


# ------------------------------------------------------------------ report


def summary_markdown(result: Result) -> str:
    lines = [f"### Image scan: {result.label} ({result.mode})", ""]
    lines.append(f"Release statements: {result.statements}.")
    if result.expired:
        lines.append(f"Statements past review_by (not applied): {result.expired}.")
    if result.invalid_statements:
        lines.append(
            "Statements with missing, invalid or over-90-day review_by (not applied): "
            f"{result.invalid_statements}."
        )
    for problem in result.problems:
        lines.append(f"- {problem}")
    lines.append("")
    if not result.scanned:
        return "\n".join(lines + ["The image was not scanned.", ""])
    lines += [
        "| Severity | Fixable | Not fixable | Suppressed (statements) |",
        "| --- | --- | --- | --- |",
    ]
    for severity in SEVERITIES:
        lines.append(
            f"| {severity} | {result.count(severity, True)} | "
            f"{result.count(severity, False)} | {result.suppressed(severity)} |"
        )
    fixable = sorted_fixable(result.kept)
    if fixable:
        lines += [
            "",
            "| Severity | Package | Installed | Fixed in | Finding | Path |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        lines += [
            f"| {f.severity} | {f.package} | {f.installed} | {f.fixed} | {f.id} "
            f"| {f.target} |"
            for f in fixable
        ]
    return "\n".join(lines) + "\n"


def _append_summary(text: str) -> None:
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(text)


def check(args: argparse.Namespace) -> int:
    if args.mode == "off":
        print("image scan: off")
        return 0
    enforce = args.mode == "enforce"
    level = "error" if enforce else "warning"
    image = args.image or (repository_name(args.ref) if args.ref else "")
    result = Result(
        label=args.label or args.ref or args.json, mode=args.mode, image=image
    )
    out = Path(args.out) if args.out else None
    if out is not None:
        out.mkdir(parents=True, exist_ok=True)

    document = load_statements(args, result)
    statements_failed = bool(result.problems)
    report: dict | None = None
    try:
        if args.json:
            report = json.loads(Path(args.json).read_text(encoding="utf-8"))
        else:
            report = run_scanner(args.ref)
        if not isinstance(report, dict) or not isinstance(
            report.get("Results") or [], list
        ):
            raise ValueError("scanner report has no Results array")
    except (OSError, ValueError, RuntimeError) as exc:
        result.problems.append(f"scan could not run: {exc}")
    if report is not None:
        result.scanned = True
        rules: list[Suppression] = []
        if document is not None:
            rules, result.expired, result.invalid_statements = suppressions(
                document, args.today or dt.date.today()
            )
            if result.invalid_statements:
                result.problems.append(
                    f"{result.invalid_statements} statements lack a valid review_by "
                    "within 90 days and were not applied"
                )
        result.kept, result.dropped = split_suppressed(findings(report), rules, image)
        if out is not None:
            (out / "scan.json").write_text(json.dumps(report), encoding="utf-8")

    for problem in result.problems:
        print(f"::{level} title=Image scan::{result.label}: {problem}")
    text = summary_markdown(result)
    print(text)
    _append_summary(text)
    if out is not None:
        (out / "summary.json").write_text(
            json.dumps(result.as_json(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        (out / "summary.md").write_text(text, encoding="utf-8")

    critical = [f for f in result.kept if f.fixable and f.severity == "CRITICAL"]
    for f in critical:
        print(
            f"::{level} title=Fixable CRITICAL package::{f.package} {f.installed} "
            f"-> {f.fixed} ({f.id}, {f.target})"
        )
    if not enforce:
        return 0
    if not result.scanned or statements_failed:
        return 2  # enforce fails closed
    return 1 if critical else 0


def summarize(args: argparse.Namespace) -> int:
    """One table for every summary.json under the given directories."""
    rows: list[dict] = []
    for directory in args.dirs:
        for path in sorted(Path(directory).rglob("summary.json")):
            try:
                rows.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError) as exc:
                print(f"::warning::{path}: {exc}")
    lines = ["## Release image scan", ""]
    if not rows:
        lines.append("No image scan reports were found in this run.")
    else:
        lines += [
            "| Image | Mode | Fixable Critical | Fixable High | Not fixable C/H "
            "| Suppressed | Statements | Notes |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        for row in sorted(rows, key=lambda r: str(r.get("label", ""))):
            counts = row.get("counts") or {}

            def n(severity: str, key: str, counts: dict = counts) -> int:
                return int((counts.get(severity) or {}).get(key, 0))

            scanned = bool(row.get("scanned"))
            notes = "not scanned" if not scanned else ""
            if row.get("problems"):
                notes = "; ".join([notes, *map(str, row["problems"])]).strip("; ")
            not_fixable = n("CRITICAL", "not_fixable") + n("HIGH", "not_fixable")
            suppressed = n("CRITICAL", "suppressed") + n("HIGH", "suppressed")
            lines.append(
                f"| {row.get('label', '')} | {row.get('mode', '')} "
                f"| {n('CRITICAL', 'fixable') if scanned else '-'} "
                f"| {n('HIGH', 'fixable') if scanned else '-'} "
                f"| {not_fixable if scanned else '-'} "
                f"| {suppressed if scanned else '-'} "
                f"| {row.get('statements', '')} | {notes} |"
            )
    text = "\n".join(lines) + "\n"
    print(text)
    _append_summary(text)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    return 0


def pinned(args: argparse.Namespace) -> int:
    """Print true when the lock pins a statements document (the leg then
    installs cosign and ORAS), else false. A malformed lock prints true, so
    `check` runs the fetch and reports the problem."""
    try:
        print("true" if read_lock(Path(args.lock)) is not None else "false")
    except StatementsError:
        print("true")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("check", help="scan one image (or read a saved scan)")
    source = one.add_mutually_exclusive_group(required=True)
    source.add_argument("--ref", help="image reference the Docker daemon can see")
    source.add_argument("--json", help="a saved scanner JSON report")
    one.add_argument("--mode", choices=MODES, default="report")
    statements = one.add_mutually_exclusive_group()
    statements.add_argument(
        "--statements-lock",
        help="deploy/release-statements.lock: the pinned, signed statements",
    )
    statements.add_argument(
        "--vex", help="a local OpenVEX file (ad-hoc scans and tests)"
    )
    one.add_argument(
        "--image", help="repository name the statements match (default: from --ref)"
    )
    one.add_argument("--label", help="name in the summary (default: the ref)")
    one.add_argument(
        "--out", help="directory for scan.json, summary.json and summary.md"
    )
    one.add_argument("--today", type=dt.date.fromisoformat, help=argparse.SUPPRESS)
    one.set_defaults(func=check)
    many = sub.add_parser("summarize", help="one table for every image of a run")
    many.add_argument("dirs", nargs="+", help="directories holding summary.json files")
    many.add_argument("--out", help="also write the table to this file")
    many.set_defaults(func=summarize)
    pin = sub.add_parser("pinned", help="does the lock pin a statements document?")
    pin.add_argument("--lock", required=True)
    pin.set_defaults(func=pinned)
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
