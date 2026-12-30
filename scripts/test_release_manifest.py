"""Unit and regression tests for scripts/release_manifest.py."""

from __future__ import annotations

import hashlib
import json
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

SCRIPT = Path(__file__).resolve().with_name("release_manifest.py")
sys.path.insert(0, str(SCRIPT.parent))
import release_manifest as rm  # noqa: E402 - scripts/ has no __init__.py


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    )
    return res.stdout.strip()


def _init(p: Path, name: str, txt: str, tag: str | None = None) -> tuple[str, str]:
    p.mkdir(parents=True, exist_ok=True)
    _git(p.parent, "init", "-b", "main", str(p))
    _git(p, "config", "user.name", "Test")
    _git(p, "config", "user.email", "t@example.com")
    (p / name).write_text(txt, encoding="utf-8")
    _git(p, "add", name)
    _git(p, "commit", "-m", f"add {name}")
    if tag:
        _git(p, "tag", "-a", tag, "-m", tag)
    return _git(p, "rev-parse", "HEAD"), _git(p, "rev-parse", "HEAD^{tree}")


def _cli(*a: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *a], capture_output=True, text=True
    )


def _flip_pack_byte(bnd: Path) -> None:
    raw = bytearray(bnd.read_bytes())
    idx = raw.index(b"PACK") + 14
    raw[idx] ^= 0xFF
    bnd.write_bytes(raw)


def _pack_bytes(objects: list[tuple[int, bytes]]) -> bytes:
    body = bytearray(b"PACK" + struct.pack(">II", 2, len(objects)))
    for obj_type, payload in objects:
        sz = len(payload)
        b0 = (obj_type << 4) | (sz & 0x0F)
        rem = sz >> 4
        if rem:
            b0 |= 0x80
            body.append(b0)
            while rem > 0x7F:
                body.append((rem & 0x7F) | 0x80)
                rem >>= 7
            body.append(rem)
        else:
            body.append(b0)
        body.extend(zlib.compress(payload))
    return bytes(body) + hashlib.sha1(body).digest()


def _bundle_header(prereqs: list[str], tip: str, ref: str = "refs/heads/main") -> bytes:
    lines = ["# v2 git bundle"]
    lines.extend(f"-{oid} prereq" for oid in prereqs)
    lines.append(f"{tip} {ref}")
    return ("\n".join(lines) + "\n\n").encode("ascii")


def _assert_rejected_bundle(
    tc: unittest.TestCase,
    b: Path,
    repo: Path,
    head: str,
    tree: str,
    bad_bnd: Path,
    label: str,
) -> None:
    gen = _cli(
        "--entry",
        f"repo=r,repo_dir={repo},ref=refs/heads/main,bundle={bad_bnd}",
    )
    tc.assertNotEqual(gen.returncode, 0, f"generate accepted {label}")

    m_bad = {
        "schema_version": 1,
        "release": None,
        "generated_at": "2026-01-01T00:00:00Z",
        "repos": [
            {
                "repo": "r",
                "ref": "refs/heads/main",
                "repo_dir": str(repo),
                "commit": head,
                "tree": tree,
                "bundle": str(bad_bnd),
                "bundle_sha256": hashlib.sha256(bad_bnd.read_bytes()).hexdigest(),
                "public_tag": None,
                "public_tag_tree": None,
                "public_tag_status": "pending",
            }
        ],
    }
    mp_bad = b / f"bad_{label}.json"
    mp_bad.write_text(json.dumps(m_bad), encoding="utf-8")
    ver = _cli("--verify", str(mp_bad))
    tc.assertNotEqual(ver.returncode, 0, f"verify accepted {label}")


class ReleaseManifestTests(unittest.TestCase):
    def test_generate_verify_and_render(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            b = Path(tmp)
            pub, priv, bnd, mp = b / "pub", b / "priv", b / "p.bundle", b / "m.json"
            cp, tp = _init(pub, "README.md", "hi\n", tag="v1.0.0")
            cr, tr = _init(priv, "s.txt", "v1\n")
            _git(pub, "bundle", "create", str(bnd), "refs/heads/main")
            sha = hashlib.sha256(bnd.read_bytes()).hexdigest()
            e1 = f"repo=pub,repo_dir={pub},ref=refs/heads/main,bundle={bnd},public_tag=v1.0.0"
            e2 = f"repo=priv,repo_dir={priv},ref=refs/heads/main,pending=true"
            gen = _cli(
                "--release", "v1.0.0", "--entry", e1, "--entry", e2, "-o", str(mp)
            )
            self.assertEqual(gen.returncode, 0, gen.stderr)
            pe, re_ = json.loads(mp.read_text(encoding="utf-8"))["repos"]
            self.assertEqual(
                (pe["commit"], pe["tree"], pe["bundle_sha256"]), (cp, tp, sha)
            )
            self.assertEqual((pe["public_tag"], pe["public_tag_tree"]), ("v1.0.0", tp))
            self.assertEqual(
                (re_["commit"], re_["tree"], re_["public_tag_status"]),
                (cr, tr, "pending"),
            )
            self.assertIsNone(re_["public_tag_tree"])
            self.assertEqual(_cli("--verify", str(mp)).returncode, 0)
            self.assertNotEqual(
                _cli("--verify", str(mp), "--require-public-tags").returncode, 0
            )
            md, htm = _cli("--render-md", str(mp)), _cli("--render-html", str(mp))
            self.assertEqual((md.returncode, htm.returncode), (0, 0))
            self.assertIn(cp, md.stdout)
            self.assertIn("PENDING", md.stdout)
            self.assertIn(f"<td><code>{tp}</code></td>", htm.stdout)

    def test_verify_rejects_mutations_and_stale_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            b = Path(tmp)
            repo, mp, bnd = b / "app", b / "m.json", b / "app.bundle"
            commit, _ = _init(repo, "app.py", "print(1)\n", tag="v2.0.0")
            _git(repo, "bundle", "create", str(bnd), "refs/heads/main")
            ent = f"repo=app,repo_dir={repo},ref=refs/heads/main,bundle={bnd},public_tag=v2.0.0"
            self.assertEqual(
                _cli("--release", "v2.0.0", "--entry", ent, "-o", str(mp)).returncode, 0
            )
            base_m = json.loads(mp.read_text(encoding="utf-8"))
            for f in ("commit", "tree", "bundle_sha256", "public_tag_tree"):
                mut = json.loads(json.dumps(base_m))
                old = mut["repos"][0][f]
                mut["repos"][0][f] = ("0" if old[0] != "0" else "1") + old[1:]
                bad = b / f"mut_{f}.json"
                bad.write_text(json.dumps(mut), encoding="utf-8")
                self.assertNotEqual(_cli("--verify", str(bad)).returncode, 0, f)
            m_bnd = rm.generate_manifest(
                [{"repo": "b", "ref": "refs/heads/main", "bundle": str(bnd)}]
            )
            rm.verify_manifest(m_bnd)
            (repo / "app.py").write_text("print(2)\n", encoding="utf-8")
            _git(repo, "commit", "-am", "bump")
            _git(repo, "tag", "v2.1.0")
            # Generation refuses tag whose tree disagrees with ref tree
            bad_tag = _cli(
                "--entry",
                f"repo=app,repo_dir={repo},ref=refs/heads/main,public_tag=v2.0.0",
            )
            self.assertNotEqual(bad_tag.returncode, 0)
            nb = b / "new.bundle"
            _git(repo, "bundle", "create", str(nb), "refs/heads/main")
            bnd.write_bytes(nb.read_bytes())
            self.assertNotEqual(_cli("--verify", str(mp)).returncode, 0)
            self.assertNotEqual(_git(repo, "rev-parse", "HEAD"), commit)

    def test_pack_corruption_rejected_with_repo_dir_and_incremental_bundle(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            b = Path(tmp)
            repo, bnd, inc, mp = (
                b / "r",
                b / "full.bundle",
                b / "inc.bundle",
                b / "m.json",
            )
            _init(repo, "a.py", "a = 1\n", tag="base")
            (repo / "a.py").write_text("a = 2\n", encoding="utf-8")
            _git(repo, "commit", "-am", "second")
            _git(repo, "bundle", "create", str(bnd), "refs/heads/main")
            _git(repo, "bundle", "create", str(inc), "base..refs/heads/main")
            self.assertEqual(
                _cli(
                    "--entry",
                    f"repo=r,repo_dir={repo},ref=refs/heads/main,bundle={inc}",
                    "-o",
                    str(mp),
                ).returncode,
                0,
            )
            self.assertEqual(_cli("--verify", str(mp)).returncode, 0)
            _flip_pack_byte(bnd)
            self.assertNotEqual(
                _cli(
                    "--entry",
                    f"repo=r,repo_dir={repo},ref=refs/heads/main,bundle={bnd}",
                ).returncode,
                0,
            )
            self.assertNotEqual(
                _cli(
                    "--entry",
                    f"repo=r,repo_dir={repo},ref=refs/heads/main,bundle={bnd}",
                    "-o",
                    str(b / "x.json"),
                ).returncode,
                0,
            )
            _flip_pack_byte(inc)
            # Re-hash tampered inc bundle in manifest so sha256 matches, isolating pack check on --verify
            m_inc = json.loads(mp.read_text(encoding="utf-8"))
            m_inc["repos"][0]["bundle_sha256"] = hashlib.sha256(
                inc.read_bytes()
            ).hexdigest()
            (b / "m_corrupt.json").write_text(json.dumps(m_inc), encoding="utf-8")
            self.assertNotEqual(
                _cli("--verify", str(b / "m_corrupt.json")).returncode, 0
            )
            # Also flip full bundle with updated sha256 while repo_dir is set -> --verify rejects
            m_full = {
                "schema_version": 1,
                "release": None,
                "generated_at": "2026-01-01T00:00:00Z",
                "repos": [
                    {
                        "repo": "r",
                        "ref": "refs/heads/main",
                        "repo_dir": str(repo),
                        "commit": _git(repo, "rev-parse", "HEAD"),
                        "tree": _git(repo, "rev-parse", "HEAD^{tree}"),
                        "bundle": str(bnd),
                        "bundle_sha256": hashlib.sha256(bnd.read_bytes()).hexdigest(),
                        "public_tag": None,
                        "public_tag_tree": None,
                        "public_tag_status": "pending",
                    }
                ],
            }
            (b / "m_full_bad.json").write_text(json.dumps(m_full), encoding="utf-8")
            self.assertNotEqual(
                _cli("--verify", str(b / "m_full_bad.json")).returncode, 0
            )

    def test_incomplete_incremental_bundle_rejected_with_repo_dir(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            b = Path(tmp)
            repo = b / "r"
            _init(repo, "a.py", "a = 1\n", tag="base")
            (repo / "a.py").write_text("a = 2\n", encoding="utf-8")
            _git(repo, "commit", "-am", "second")
            head = _git(repo, "rev-parse", "HEAD")
            tree = _git(repo, "rev-parse", "HEAD^{tree}")

            real_inc = b / "real_inc.bundle"
            _git(repo, "bundle", "create", str(real_inc), "base..refs/heads/main")
            raw = real_inc.read_bytes()
            hdr = raw[: raw.index(b"\n\n") + 2]

            # 1) Empty-pack incremental bundle (0 objects)
            empty_inc = b / "empty_inc.bundle"
            empty_inc.write_bytes(hdr + _pack_bytes([]))

            # 2) Commit-only incremental bundle (missing tree & blob)
            commit_raw = subprocess.run(
                ["git", "-C", str(repo), "cat-file", "commit", head],
                capture_output=True,
                check=True,
            ).stdout
            commit_only_inc = b / "commit_only_inc.bundle"
            commit_only_inc.write_bytes(hdr + _pack_bytes([(1, commit_raw)]))

            # 3) Unrelated-blob incremental bundle
            blob_only_inc = b / "blob_only_inc.bundle"
            blob_only_inc.write_bytes(hdr + _pack_bytes([(3, b"unrelated\n")]))

            # Valid incremental bundle passes both generate and --verify
            valid_m = b / "valid.json"
            self.assertEqual(
                _cli(
                    "--entry",
                    f"repo=r,repo_dir={repo},ref=refs/heads/main,bundle={real_inc}",
                    "-o",
                    str(valid_m),
                ).returncode,
                0,
            )
            self.assertEqual(_cli("--verify", str(valid_m)).returncode, 0)

            for bad_bnd in (empty_inc, commit_only_inc, blob_only_inc):
                _assert_rejected_bundle(
                    self, b, repo, head, tree, bad_bnd, bad_bnd.stem
                )

    def test_non_ancestor_prerequisite_attacks_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            b = Path(tmp)
            repo = b / "r"
            base, _ = _init(repo, "a.py", "a = 1\n", tag="base")
            (repo / "a.py").write_text("a = 2\n", encoding="utf-8")
            _git(repo, "commit", "-am", "tip")
            tip = _git(repo, "rev-parse", "HEAD")
            tree = _git(repo, "rev-parse", "HEAD^{tree}")

            # Descendant branch whose tip reaches `tip`
            _git(repo, "checkout", "-b", "desc")
            (repo / "a.py").write_text("a = 3\n", encoding="utf-8")
            _git(repo, "commit", "-am", "descendant")
            desc = _git(repo, "rev-parse", "HEAD")

            # Same-tree non-ancestor commit branched off `base`
            same_tree = _git(
                repo, "commit-tree", f"{tip}^{{tree}}", "-p", base, "-m", "sibling"
            )
            _git(repo, "update-ref", "refs/heads/sibling", same_tree)
            _git(repo, "checkout", "main")

            commit_raw = subprocess.run(
                ["git", "-C", str(repo), "cat-file", "commit", tip],
                capture_output=True,
                check=True,
            ).stdout
            attacks = {
                "tip_empty": _bundle_header([tip], tip) + _pack_bytes([]),
                "desc_empty": _bundle_header([desc], tip) + _pack_bytes([]),
                "tip_blob": _bundle_header([tip], tip)
                + _pack_bytes([(3, b"unrelated\n")]),
                "same_tree_sibling": _bundle_header([same_tree], tip)
                + _pack_bytes([(1, commit_raw)]),
            }
            for name, payload in attacks.items():
                bnd = b / f"{name}.bundle"
                bnd.write_bytes(payload)
                _assert_rejected_bundle(self, b, repo, tip, tree, bnd, name)


def _candidate(**changes: object) -> dict[str, object]:
    fa, ee = "a" * 40, "b" * 40
    images = [
        {"name": name, "digest": "sha256:" + str(i) * 64}
        for i, name in enumerate(("deploy-host", "console", "edge"), start=1)
    ]
    return {
        "fa_revision": fa,
        "ee_revision": ee,
        "ee_ci": {"commit": ee, "status": "passed"},
        "smoke": {"status": "passed"},
        "images": images,
        **changes,
    }


class CandidateSetTests(unittest.TestCase):
    def test_a_complete_set_is_attested_as_evidence_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            source, out = Path(tmp) / "set.json", Path(tmp) / "out" / "att.json"
            source.write_text(json.dumps(_candidate()), encoding="utf-8")
            res = _cli("--candidate-set", str(source), "--attestation", str(out))
            self.assertEqual(res.returncode, 0, res.stderr)
            written = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(
            [i["name"] for i in written["images"]], ["deploy-host", "console", "edge"]
        )
        self.assertIs(written["promotion"], False)

    def test_what_is_missing_or_wrong_is_refused(self) -> None:
        images = _candidate()["images"]
        assert isinstance(images, list)
        for says, changes in {
            "missing candidate image": {"images": images[:2]},
            "duplicate candidate image": {"images": [*images, images[0]]},
            "unknown candidate image": {"images": [*images, {"name": "other"}]},
            "invalid edge digest": {
                "images": [*images[:2], {"name": "edge", "digest": "latest"}]
            },
            "does not match expected digest": {
                "digests": {"console": "sha256:" + "f" * 64}
            },
            "EE CI result is for": {"ee_ci": {"commit": "c" * 40, "status": "passed"}},
            "EE CI is not passing": {"ee_ci": {"commit": "b" * 40, "status": "failed"}},
            "smoke is not passing": {"smoke": {"status": "failed"}},
            "requires smoke result": {"smoke": None},
            "fa_revision differs": {
                "images": [*images[:2], {**images[2], "fa_revision": "d" * 40}]
            },
        }.items():
            with (
                self.subTest(says),
                self.assertRaisesRegex(rm.ManifestError, says),
            ):
                rm.verify_candidate_set(_candidate(**changes))


if __name__ == "__main__":
    unittest.main()
