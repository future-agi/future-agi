#!/usr/bin/env python3
"""Generate, verify, and render structured multi-repo release manifests.

Public tags pin tree OIDs rather than commit SHAs so sanitized mirrors with
rewritten history still verify against the tested tree.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_H40 = re.compile(r"^[0-9a-f]{40}$")
_H64 = re.compile(r"^[0-9a-f]{64}$")
_COLS = "Repo Ref Commit Tree Bundle-SHA256 Tag Tag-Tree Status".split()


class ManifestError(Exception):
    """Raised on manifest generation, verification, or rendering failure."""


def _git(args: list[str], cwd: Path | None = None) -> str:
    cmd = ["git", *(["-C", str(cwd)] if cwd else []), *args]
    env = {**os.environ, "LC_ALL": "C"}
    r = subprocess.run(cmd, capture_output=True, text=True, check=False, env=env)
    if r.returncode:
        raise ManifestError(f"git {args[0]}: {(r.stderr or r.stdout).strip()}")
    return r.stdout.strip()


def _hex(val: Any, pat: re.Pattern[str], lbl: str) -> str:
    if not isinstance(val, str) or not pat.fullmatch(val):
        raise ManifestError(f"invalid {lbl}: {val!r}")
    return val


def _sha256(path: Path) -> str:
    if not path.is_file():
        raise ManifestError(f"bundle not found: {path}")
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _rev_tree(rdir: Path, rev: str) -> tuple[str, str]:
    c = _git(["rev-parse", "--verify", f"{rev}^{{commit}}"], rdir)
    t = _git(["rev-parse", "--verify", f"{rev}^{{tree}}"], rdir)
    return _hex(c, _H40, rev), _hex(t, _H40, rev)


def _bundle_prereqs(bnd: Path) -> list[str]:
    prereqs: list[str] = []
    with bnd.open("rb") as fh:
        for raw_line in fh:
            line = raw_line.rstrip(b"\r\n")
            if not line:
                break
            if line.startswith(b"-"):
                parts = line[1:].split(None, 1)
                if not parts:
                    raise ManifestError(f"invalid prerequisite in {bnd}")
                oid = parts[0].decode("ascii", errors="replace")
                prereqs.append(_hex(oid, _H40, "prerequisite"))
    return prereqs


def _bundle_state(bnd: Path, ref: str, rdir: Path | None) -> tuple[str, str, str]:
    sha = _sha256(bnd)
    lines = _git(["bundle", "list-heads", str(bnd)]).splitlines()
    heads = {p[1]: p[0] for ln in lines if len(p := ln.split()) >= 2}
    if ref not in heads:
        raise ManifestError(f"ref {ref!r} missing from {bnd}")
    commit, abs_b = _hex(heads[ref], _H40, ref), bnd.resolve()
    prereqs: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        bare = Path(tmp) / "v.git"
        _git(["init", "--bare", "--quiet", str(bare)])
        try:
            _git(["bundle", "verify", str(abs_b)], bare)
        except ManifestError as exc:
            # Incremental bundles lack prerequisite commits in an empty repo; seed
            # ONLY the declared prerequisites from repo_dir (never alternates) so
            # missing release objects cannot resolve from repo_dir.
            if not rdir or "prerequisite" not in str(exc).lower():
                raise
            prereqs = _bundle_prereqs(abs_b)
            if not prereqs:
                raise
            seed_specs = [
                f"{oid}:refs/prereqs/p{idx}" for idx, oid in enumerate(prereqs)
            ]
            _git(
                [
                    "fetch",
                    "--no-tags",
                    "--upload-pack=git -c uploadpack.allowAnySHA1InWant=true upload-pack",
                    str(rdir.resolve()),
                    *seed_specs,
                ],
                bare,
            )
            _git(["bundle", "verify", str(abs_b)], bare)
            present = subprocess.run(
                ["git", "-C", str(bare), "cat-file", "-e", commit],
                capture_output=True,
                check=False,
                env={**os.environ, "LC_ALL": "C"},
            )
            if present.returncode == 0:
                raise ManifestError(
                    f"bundle head {commit} present in prerequisites"
                ) from None
        _git(["bundle", "unbundle", str(abs_b)], bare)
        _git(
            [
                "-c",
                "fetch.fsckObjects=true",
                "fetch",
                "--no-tags",
                str(abs_b),
                f"{ref}:refs/verify/head",
            ],
            bare,
        )
        fetched = _git(["rev-parse", "--verify", "refs/verify/head"], bare)
        if fetched != commit:
            raise ManifestError(f"bundle head {fetched} != {commit}")
        head_commit = _git(["rev-parse", "--verify", "refs/verify/head^{commit}"], bare)
        for prereq in prereqs:
            prereq_commit = _git(
                ["rev-parse", "--verify", f"{prereq}^{{commit}}"], bare
            )
            if prereq == commit or prereq_commit == head_commit:
                raise ManifestError(f"prerequisite {prereq} matches bundle head")
            anc = subprocess.run(
                [
                    "git",
                    "-C",
                    str(bare),
                    "merge-base",
                    "--is-ancestor",
                    prereq_commit,
                    head_commit,
                ],
                capture_output=True,
                check=False,
                env={**os.environ, "LC_ALL": "C"},
            )
            if anc.returncode:
                raise ManifestError(
                    f"prerequisite {prereq} is not a strict ancestor of {head_commit}"
                )
        tree = _git(["rev-parse", "--verify", "refs/verify/head^{tree}"], bare)
    return sha, commit, _hex(tree, _H40, ref)


def _p(v: Any) -> Path | None:
    return Path(v) if v else None


def _inspect(s: dict[str, Any], ov: dict[str, dict[str, Path]]) -> dict[str, Any]:
    repo = str(s.get("repo") or "").strip()
    ref = str(s.get("ref") or "").strip()
    if not repo or not ref:
        raise ManifestError("entry requires 'repo' and 'ref'")
    bnd = ov.get("b", {}).get(repo) or _p(s.get("bundle"))
    rdir = ov.get("r", {}).get(repo) or _p(s.get("repo_dir") or s.get("dir"))
    pdir = ov.get("p", {}).get(repo) or _p(s.get("public_repo_dir"))
    if not bnd and not rdir:
        raise ManifestError(f"{repo}: provide bundle or repo_dir")
    bsha, commit, tree = _bundle_state(bnd, ref, rdir) if bnd else (None, "", "")
    if rdir:
        dc, dt = _rev_tree(rdir, ref)
        if bnd and (dc != commit or dt != tree):
            raise ManifestError(f"{repo}: bundle ({commit}/{tree}) != repo")
        commit, tree = dc, dt
    ptag = str(s.get("public_tag") or "").strip() or None
    st = s.get("public_tag_status")
    pending = st == "pending" if st else bool(s.get("pending") or not ptag)
    if pending:
        ptree, status = None, "pending"
    else:
        lookup = pdir or rdir
        if not ptag or not lookup:
            raise ManifestError(f"{repo}: tag {ptag!r} requires repo_dir")
        tref = ptag if ptag.startswith("refs/tags/") else f"refs/tags/{ptag}"
        _, ptree = _rev_tree(lookup, tref)
        if ptree != tree:
            raise ManifestError(f"{repo}: tag {ptag!r} tree {ptree} != {tree}")
        status = "published"
    out: dict[str, Any] = {
        "repo": repo,
        "ref": ref,
        "commit": commit,
        "tree": tree,
        "bundle": str(bnd) if bnd else None,
        "bundle_sha256": bsha,
        "public_tag": ptag,
        "public_tag_tree": ptree,
        "public_tag_status": status,
    }
    return {
        **out,
        **({"repo_dir": str(rdir)} if rdir else {}),
        **({"public_repo_dir": str(pdir)} if pdir else {}),
    }


def generate_manifest(
    specs: list[dict[str, Any]], release: str | None = None
) -> dict[str, Any]:
    if not specs:
        raise ManifestError("at least one repo entry is required")
    repos = [_inspect(spec, {}) for spec in specs]
    if len({e["repo"] for e in repos}) != len(repos):
        raise ManifestError("duplicate repo entry")
    ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"schema_version": 1, "release": release, "generated_at": ts, "repos": repos}


def _shape(m: Any) -> list[dict[str, Any]]:
    repos = (
        m.get("repos") if isinstance(m, dict) and m.get("schema_version") == 1 else None
    )
    if not isinstance(repos, list) or not repos:
        raise ManifestError("invalid manifest or empty 'repos'")
    return repos


def verify_manifest(
    manifest: dict[str, Any],
    *,
    repo_dirs: dict[str, Path] | None = None,
    public_dirs: dict[str, Path] | None = None,
    bundles: dict[str, Path] | None = None,
    require_public_tags: bool = False,
) -> None:
    ov = {"r": repo_dirs or {}, "p": public_dirs or {}, "b": bundles or {}}
    errs: list[str] = []
    seen: set[str] = set()
    for idx, e in enumerate(_shape(manifest)):
        repo = e.get("repo") if isinstance(e, dict) else None
        if not isinstance(repo, str) or not repo or repo in seen:
            errs.append(f"entry[{idx}]: invalid or duplicate repo")
            continue
        seen.add(repo)
        try:
            _hex(e.get("commit"), _H40, "commit")
            _hex(e.get("tree"), _H40, "tree")
            bsha = e.get("bundle_sha256")
            if bool(e.get("bundle")) != bool(bsha):
                raise ManifestError("bundle and bundle_sha256 must agree")
            if bsha is not None:
                _hex(bsha, _H64, "bundle_sha256")
            ptree = e.get("public_tag_tree")
            st = e.get("public_tag_status") or ("published" if ptree else "pending")
            if st not in {"pending", "published"}:
                raise ManifestError(f"invalid status {st!r}")
            if st == "pending" and (ptree is not None or require_public_tags):
                raise ManifestError("pending tag rejected")
            if st == "published":
                _hex(ptree, _H40, "public_tag_tree")
            live = _inspect(e, ov)
            for k in ("commit", "tree", "bundle_sha256", "public_tag_tree"):
                if live[k] != e.get(k):
                    raise ManifestError(f"{k} mismatch: {e.get(k)!r} != {live[k]!r}")
        except ManifestError as exc:
            errs.append(f"{repo}: {exc}")
    if errs:
        raise ManifestError("\n".join(errs))


def _row(e: dict[str, Any]) -> list[str]:
    pt = e.get("public_tag_tree")
    st = e.get("public_tag_status") or ("published" if pt else "pending")
    b = e.get("bundle_sha256") or "-"
    tg = e.get("public_tag") or "PENDING"
    return [
        str(x)
        for x in (
            e["repo"],
            e["ref"],
            e["commit"],
            e["tree"],
            b,
            tg,
            pt or "PENDING",
            st,
        )
    ]


def render_markdown(m: dict[str, Any]) -> str:
    h = "| " + " | ".join(_COLS) + " |"
    s = "| " + " | ".join("---" for _ in _COLS) + " |"
    rows = ["| " + " | ".join(f"`{c}`" for c in _row(e)) + " |" for e in _shape(m)]
    rel, ts = m.get("release") or "unreleased", m.get("generated_at", "")
    return (
        "\n".join([f"# Release Certificate: `{rel}`", f"- At: `{ts}`", "", h, s, *rows])
        + "\n"
    )


def render_html(m: dict[str, Any]) -> str:
    esc = html.escape
    rel = esc(str(m.get("release") or "unreleased"), True)
    ts = esc(str(m.get("generated_at", "")), True)
    th = "".join(f"<th>{c}</th>" for c in _COLS)
    rows = "".join(
        "<tr>"
        + "".join(f"<td><code>{esc(c, True)}</code></td>" for c in _row(e))
        + "</tr>"
        for e in _shape(m)
    )
    return f"<!doctype html><html><head><meta charset='utf-8'><title>{rel}</title></head><body><h1>Release Certificate: {rel}</h1><p>At: <code>{ts}</code></p><table><thead><tr>{th}</tr></thead><tbody>{rows}</tbody></table></body></html>\n"


def _parse_entry(raw: str) -> dict[str, Any]:
    if (text := raw.strip()).startswith("{"):
        obj = json.loads(text)
        if not isinstance(obj, dict):
            raise ManifestError("--entry JSON must be an object")
        return obj
    spec: dict[str, Any] = {}
    for pair in text.split(","):
        k, sep, v = pair.partition("=")
        if not sep:
            raise ManifestError(f"invalid --entry pair: {pair!r}")
        key, val = k.strip(), v.strip()
        spec[key] = val.lower() in {"1", "true", "yes"} if key == "pending" else val
    return spec


def _to_map(items: list[str]) -> dict[str, Path]:
    return {
        k.strip(): Path(v.strip()) for i in items for k, s, v in [i.partition("=")] if s
    }


_CANDIDATE_IMAGES = ("deploy-host", "console", "edge")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


def _candidate_hex(value: Any, label: str) -> str:
    return _hex(value, _H40, label)


def _candidate_digest(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _DIGEST.fullmatch(value):
        raise ManifestError(f"invalid {label}: {value!r}")
    return value


def _candidate_status(value: Any, label: str) -> None:
    if value not in (True, "passed", "pass", "green", "success"):
        raise ManifestError(f"{label} is not passing")


def verify_candidate_set(candidate: dict[str, Any]) -> dict[str, Any]:
    """Validate candidate image provenance without contacting a registry.

    A candidate is deliberately evidence only: each hosted image must have a
    digest, FA and EE source revision, a successful EE CI result for that exact
    revision, and a successful smoke result.  The three image names are fixed so
    a missing or misspelled image cannot silently pass.
    """
    if not isinstance(candidate, dict):
        raise ManifestError("candidate set must be an object")
    images = candidate.get("images")
    if isinstance(images, dict):
        images = [
            dict(value, name=name) if isinstance(value, dict) else value
            for name, value in images.items()
        ]
    if not isinstance(images, list):
        raise ManifestError("candidate set requires an images list or object")
    by_name: dict[str, dict[str, Any]] = {}
    for image in images:
        if not isinstance(image, dict):
            raise ManifestError("each candidate image must be an object")
        name = image.get("name")
        if name in by_name:
            raise ManifestError(f"duplicate candidate image: {name!r}")
        if name not in _CANDIDATE_IMAGES:
            raise ManifestError(f"unknown candidate image: {name!r}")
        by_name[name] = image
    missing = [name for name in _CANDIDATE_IMAGES if name not in by_name]
    if missing:
        raise ManifestError("missing candidate image(s): " + ", ".join(missing))

    candidate_fa = candidate.get("fa_revision")
    if candidate_fa is not None:
        _candidate_hex(candidate_fa, "fa_revision")
    candidate_ee = candidate.get("ee_revision")
    if candidate_ee is not None:
        _candidate_hex(candidate_ee, "ee_revision")
    expected_digests = candidate.get("digests", {})
    if expected_digests is not None and not isinstance(expected_digests, dict):
        raise ManifestError("digests must be an object when provided")
    common_ci = candidate.get("ee_ci")
    if common_ci is not None and not isinstance(common_ci, dict):
        raise ManifestError("ee_ci must be an object when provided")
    common_smoke = candidate.get("smoke")
    if common_smoke is not None and not isinstance(common_smoke, dict):
        raise ManifestError("smoke must be an object when provided")
    checked: list[dict[str, Any]] = []
    for name in _CANDIDATE_IMAGES:
        image = by_name[name]
        digest = _candidate_digest(
            image.get("digest", image.get("registry_digest")), f"{name} digest"
        )
        source = image.get("source")
        if source is not None and not isinstance(source, dict):
            raise ManifestError(f"{name} source must be an object")
        source = source or {}
        expected = image.get("expected_digest", image.get("published_digest"))
        if expected is None and isinstance(expected_digests, dict):
            expected = expected_digests.get(name)
        if expected is not None and digest != _candidate_digest(
            expected, f"{name} expected digest"
        ):
            raise ManifestError(f"{name} digest does not match expected digest")
        fa = image.get(
            "fa_revision",
            image.get(
                "fa_sha", source.get("fa_revision", source.get("fa_sha", candidate_fa))
            ),
        )
        ee = image.get(
            "ee_revision",
            image.get(
                "ee_sha", source.get("ee_revision", source.get("ee_sha", candidate_ee))
            ),
        )
        _candidate_hex(fa, f"{name} fa_revision")
        _candidate_hex(ee, f"{name} ee_revision")
        if candidate_fa is not None and fa != candidate_fa:
            raise ManifestError(
                f"{name} fa_revision differs from candidate fa_revision"
            )
        if candidate_ee is not None and ee != candidate_ee:
            raise ManifestError(
                f"{name} ee_revision differs from candidate ee_revision"
            )
        ci = image.get("ee_ci", common_ci)
        if not isinstance(ci, dict):
            raise ManifestError(f"{name} requires ee_ci result")
        ci_commit = ci.get("commit", ci.get("revision", ci.get("sha")))
        _candidate_hex(ci_commit, f"{name} ee_ci commit")
        if ci_commit != ee:
            raise ManifestError(
                f"{name} EE CI result is for {ci_commit}, expected {ee}"
            )
        _candidate_status(
            ci.get("status", ci.get("conclusion", ci.get("passed"))), f"{name} EE CI"
        )
        smoke = image.get("smoke", common_smoke)
        if not isinstance(smoke, dict):
            raise ManifestError(f"{name} requires smoke result")
        smoke_value = smoke.get("status", smoke.get("conclusion", smoke.get("passed")))
        if smoke_value is False:
            raise ManifestError(f"{name} smoke is not passing")
        _candidate_status(smoke_value, f"{name} smoke")
        checked.append(
            {
                "name": name,
                "digest": digest,
                "fa_revision": fa,
                "ee_revision": ee,
                "ee_ci": {"commit": ci_commit, "status": "passed"},
                "smoke": {"status": "passed"},
            }
        )
    fa_values = {item["fa_revision"] for item in checked}
    ee_values = {item["ee_revision"] for item in checked}
    if len(fa_values) != 1 or len(ee_values) != 1:
        raise ManifestError("candidate images must use one FA and one EE revision")
    return {
        "schema_version": 1,
        "evidence": "candidate",
        "promotion": False,
        "fa_revision": candidate_fa or checked[0]["fa_revision"],
        "ee_revision": candidate_ee or checked[0]["ee_revision"],
        "images": checked,
    }


def write_candidate_attestation(
    candidate: dict[str, Any], output: Path
) -> dict[str, Any]:
    """Validate and write a deterministic, explicitly non-promotion attestation."""
    attestation = verify_candidate_set(candidate)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(attestation, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return attestation


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    for (
        f
    ) in "--release --spec --verify --render-md --render-html --candidate-set".split():
        ap.add_argument(f)
    for f in "--entry --repo-dir --public-repo-dir --bundle".split():
        ap.add_argument(f, action="append", default=[])
    ap.add_argument("-o", "--output")
    ap.add_argument("--require-public-tags", action="store_true")
    ap.add_argument("--attestation", help="write a candidate-evidence attestation")
    a = ap.parse_args(argv)
    try:
        if a.candidate_set:
            candidate = json.loads(Path(a.candidate_set).read_text(encoding="utf-8"))
            destination = a.attestation or a.output
            if destination:
                write_candidate_attestation(candidate, Path(destination))
            else:
                verify_candidate_set(candidate)
            return 0
        if a.verify:
            d = json.loads(Path(a.verify).read_text(encoding="utf-8"))
            verify_manifest(
                d,
                repo_dirs=_to_map(a.repo_dir),
                public_dirs=_to_map(a.public_repo_dir),
                bundles=_to_map(a.bundle),
                require_public_tags=a.require_public_tags,
            )
        if a.render_md or a.render_html:
            src = Path(a.render_md or a.render_html).read_text(encoding="utf-8")
            txt = (render_markdown if a.render_md else render_html)(json.loads(src))
        elif a.verify and not (a.spec or a.entry):
            return 0
        else:
            specs, rel = [_parse_entry(e) for e in a.entry], a.release
            if a.spec:
                sd = json.loads(Path(a.spec).read_text(encoding="utf-8"))
                rel = rel or sd.get("release")
                specs = [*sd.get("repos", sd.get("entries", [])), *specs]
            txt = json.dumps(generate_manifest(specs, release=rel), indent=2) + "\n"
        Path(a.output).write_text(
            txt, encoding="utf-8"
        ) if a.output else sys.stdout.write(txt)
        return 0
    except (ManifestError, OSError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
