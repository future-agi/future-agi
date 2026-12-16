"""Unit and regression tests for scripts/release_manifest.py."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "release_manifest.py"
sys.path.insert(0, str(SCRIPT.parent))
import release_manifest as rm  # noqa: E402 - scripts/ has no __init__.py


def _git(repo: Path, *args: str) -> str:
    cmd = ["git", "-C", str(repo), *args]
    return subprocess.run(
        cmd, capture_output=True, text=True, check=True
    ).stdout.strip()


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
            self.assertEqual(pe["commit"], cp)
            self.assertEqual((pe["tree"], pe["bundle_sha256"]), (tp, sha))
            self.assertEqual((pe["public_tag"], pe["public_tag_tree"]), ("v1.0.0", tp))
            self.assertEqual((re_["commit"], re_["tree"]), (cr, tr))
            self.assertEqual(re_["public_tag_status"], "pending")
            self.assertIsNone(re_["public_tag_tree"])
            self.assertEqual(_cli("--verify", str(mp)).returncode, 0)
            bad = _cli("--verify", str(mp), "--require-public-tags")
            self.assertNotEqual(bad.returncode, 0)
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
                _cli("--release", "v2.0.0", "--entry", ent, "-o", str(mp)).returncode,
                0,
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
            nb = b / "new.bundle"
            _git(repo, "bundle", "create", str(nb), "refs/heads/main")
            bnd.write_bytes(nb.read_bytes())
            self.assertNotEqual(_cli("--verify", str(mp)).returncode, 0)
            self.assertNotEqual(_git(repo, "rev-parse", "HEAD"), commit)


if __name__ == "__main__":
    unittest.main()
