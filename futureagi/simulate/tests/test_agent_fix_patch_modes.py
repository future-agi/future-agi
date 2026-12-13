import subprocess

from simulate.services.agent_fix_engine import candidate_patch


def test_patch_preserves_executable_mode_for_new_shebang_files(tmp_path):
    files = {"bin/respond": b"#!/bin/sh\nexit 0\n", "notes.txt": b"plain text\n"}
    patch = candidate_patch({}, files, [])

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "apply", "--index"], input=patch, cwd=tmp_path, check=True)
    for path, mode in [("bin/respond", "100755"), ("notes.txt", "100644")]:
        entry = subprocess.check_output(["git", "ls-files", "-s", path], cwd=tmp_path)
        assert entry.split()[0].decode() == mode
        assert bool((tmp_path / path).stat().st_mode & 0o100) == (mode == "100755")
        assert (tmp_path / path).read_bytes() == files[path]
