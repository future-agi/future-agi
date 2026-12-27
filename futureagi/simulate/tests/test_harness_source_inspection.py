"""Unit tests for pure static source inspection (PLAT-2)."""

from __future__ import annotations

import io
import socket
import tarfile
import time

import pytest

from simulate.services.harness_source_inspection import (
    entry_finding,
    finding_to_preflight_check,
    inspect_source,
    manifest_finding,
)


def _tarball(files: dict[str, bytes | str], *, prefix: str = "source/") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for rel_path, content in files.items():
            raw = content.encode("utf-8") if isinstance(content, str) else content
            info = tarfile.TarInfo(name=f"{prefix}{rel_path}")
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


def _finding(inspection, check_id: str):
    return next(f for f in inspection.findings if f.id == check_id)


def test_go_only_tarball_blocks_with_language_unsupported():
    archive = _tarball(
        {
            "go.mod": "module example.com/adk-go\n\ngo 1.23\n",
            "main.go": "package main\n\nfunc main() {}\n",
        }
    )

    result = inspect_source(archive)

    assert result.has_blocker is True
    assert result.languages == frozenset({"go"})
    lang = _finding(result, "source.language")
    assert lang.status == "block"
    assert lang.reason_code == "language_unsupported"
    assert lang.attribution == "outside_scope"
    assert lang.fields["language"] == "Go"
    assert ("go.mod", 1) in lang.evidence
    check = finding_to_preflight_check(lang)
    assert check["status"] == "block"
    assert check["reason_code"] == "language_unsupported"
    assert check["attribution"] == "outside_scope"
    assert check["evidence"][0]["path"] == "go.mod"


def test_committed_openai_secret_blocks_without_echoing_value():
    secret = "sk-proj1234567890abcdefghij"  # 24 chars after sk-
    archive = _tarball(
        {
            "pyproject.toml": '[project]\nname = "agent"\n',
            "app/config.py": f'import os\nAPI_KEY = "{secret}"\n',
        }
    )

    result = inspect_source(archive)

    assert result.has_blocker is True
    sec = _finding(result, "source.secret_in_repo")
    assert sec.status == "block"
    assert sec.reason_code == "secret_in_repo"
    assert sec.attribution == "user_actionable"
    assert sec.evidence == (("app/config.py", 2),)
    assert sec.fields == {"path": "app/config.py", "line": 2}
    check = finding_to_preflight_check(sec)
    assert secret not in str(sec)
    assert secret not in str(check)


def test_placeholder_short_sk_key_and_alk_sensitive_files_do_not_block():
    # "my-openai-api-key" is 17 chars (<20), AND ALK's _sensitive_file omits
    # .env, .env.* (like .env.example with sk-your-openai-api-key-here), .pem,
    # and .key from packaging instead of refusing the repo (D7/D8).
    archive = _tarball(
        {
            "pyproject.toml": '[project]\nname = "agent"\n',
            ".env.example": "OPENAI_API_KEY=sk-your-openai-api-key-here\n",
            ".env": "OPENAI_API_KEY=sk-liveSecretValue1234567890abcdef\n",
            "certs/server.key": "-----BEGIN RSA PRIVATE KEY-----\nMIIEvQIBADAN\n-----END RSA PRIVATE KEY-----\n",
            "certs/private.pem": "-----BEGIN RSA PRIVATE KEY-----\nMIIEvQIBADAN\n-----END RSA PRIVATE KEY-----\n",
            "agent.py": 'import os\nEXAMPLE = "sk-my-openai-api-key"\nKEY = os.getenv("OPENAI_API_KEY")\n',
        }
    )

    result = inspect_source(archive)

    assert result.has_blocker is False
    sec = _finding(result, "source.secret_in_repo")
    assert sec.status == "pass"
    assert sec.reason_code is None


def test_pem_ellipsis_example_passes_while_embedded_pem_in_code_blocks():
    safe_archive = _tarball(
        {
            "pyproject.toml": '[project]\nname = "agent"\n',
            "README.md": "-----BEGIN PRIVATE KEY-----\n...\n-----END PRIVATE KEY-----\n",
        }
    )
    assert (
        _finding(inspect_source(safe_archive), "source.secret_in_repo").status == "pass"
    )

    leaked = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC"
    bad_archive = _tarball(
        {
            "pyproject.toml": '[project]\nname = "agent"\n',
            "app/keys.py": (
                f'KEY = """-----BEGIN RSA PRIVATE KEY-----\n{leaked}\n-----END RSA PRIVATE KEY-----"""\n'
            ),
        }
    )
    res = inspect_source(bad_archive)
    sec = _finding(res, "source.secret_in_repo")
    assert sec.status == "block"
    assert sec.reason_code == "secret_in_repo"
    assert sec.evidence == (("app/keys.py", 1),)
    assert leaked not in str(sec)


def test_github_and_aws_secrets_block_in_committed_config():
    gh_token = "ghp_1234567890abcdefghij123456"
    aws_key = "AKIAIOSFODNN7EXAMPLE"
    archive = _tarball(
        {
            "package.json": '{"name": "agent"}',
            "work/config.yaml": f"gh: {gh_token}\naws: {aws_key}\n",
        }
    )

    res = inspect_source(archive)
    sec = _finding(res, "source.secret_in_repo")
    assert sec.status == "block"
    # A real repo folder named "work/" must not be stripped from evidence paths.
    assert ("work/config.yaml", 1) in sec.evidence
    assert ("work/config.yaml", 2) in sec.evidence
    assert gh_token not in str(sec)
    assert aws_key not in str(sec)


def test_truncated_scan_never_emits_absence_blockers():
    # Tar entries in alphabetical order: docs/go.mod + 4,001 docs/*.md hit the
    # 4,000-file scan cap before pyproject.toml and src/main.py are reached.
    files: dict[str, str] = {"docs/go.mod": "module docs\n"}
    for idx in range(4005):
        files[f"docs/page_{idx:04d}.md"] = "# doc\n"
    files["pyproject.toml"] = '[project]\nname = "agent"\n'
    files["src/main.py"] = "print('ok')\n"
    archive = _tarball(files)

    res = inspect_source(archive)

    assert res.has_blocker is False
    assert _finding(res, "source.language").status == "pass"


def test_compose_repo_and_subfolder_with_root_manifest_not_falsely_blocked():
    compose_archive = _tarball(
        {
            "docker-compose.yml": (
                "services:\n  app:\n    image: python:3.12-slim\n    command: python app.py\n"
            ),
            "go.mod": "module example.com/svc\n",
        }
    )
    assert inspect_source(compose_archive).has_blocker is False

    monorepo = _tarball(
        {
            "pyproject.toml": '[project]\nname = "mono"\n',
            "agents/cfg/config.yaml": "name: support\n",
        }
    )
    assert inspect_source(monorepo, subfolder="agents/cfg").has_blocker is False


def test_monorepo_subfolder_candidates_detected_safely_without_root_manifest():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        entries = {
            "source/examples/travel/pyproject.toml": b'[project]\nname = "travel"\n',
            "source/examples/support/package.json": b'{"name": "support"}',
            "source/vendor/ignored/package.json": b'{"name": "vendor"}',
            "source/.hidden/pyproject.toml": b'[project]\nname = "hidden"\n',
            "source/docs/demo/pyproject.toml": b'[project]\nname = "doc"\n',
            "source/a/b/c/d/pyproject.toml": b'[project]\nname = "too-deep"\n',
        }
        for name, raw in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))
        # Symlinked manifest must be ignored.
        sym = tarfile.TarInfo(name="source/examples/symlinked/pyproject.toml")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "/etc/passwd"
        tar.addfile(sym)

    res = inspect_source(buf.getvalue())
    assert res.has_blocker is False
    assert res.subfolder_candidates == ("examples/support", "examples/travel")

    # Selecting a subfolder clears subfolder_candidates.
    scoped = inspect_source(buf.getvalue(), subfolder="examples/travel")
    assert scoped.has_blocker is False
    assert scoped.subfolder_candidates == ()

    # Presence of a root manifest suppresses subfolder_candidates regardless of tar order.
    with_root = _tarball(
        {
            "examples/travel/pyproject.toml": '[project]\nname = "travel"\n',
            "pyproject.toml": '[project]\nname = "root"\n',
        }
    )
    assert inspect_source(with_root).subfolder_candidates == ()


def test_env_reads_generalized_across_python_js_deno_with_relative_path_and_line():
    archive = _tarball(
        {
            "package.json": '{"name": "agent"}',
            "src/maps.ts": (
                "/* multi-line\n"
                "   comment preserving line numbers\n"
                "*/\n"
                "const key = process.env.AMAP_API_KEY;\n"
                'const alt = process.env["WEATHER_TOKEN"];\n'
                'const deno = Deno.env.get("DENO_SECRET");\n'
                "// const ignored = process.env.COMMENTED_OUT_KEY;\n"
            ),
            "app/tools.py": (
                "import os\n"
                "# os.environ['COMMENTED_PY_KEY']\n"
                'a = os.environ["REQUIRED_PY_KEY"]\n'
                'b = os.getenv("OPTIONAL_PY_KEY")\n'
                'c = os.environ.get("FALLBACK_PY_KEY")\n'
            ),
        }
    )

    res = inspect_source(archive)

    assert res.has_blocker is False
    assert res.env_reads["AMAP_API_KEY"] == (("src/maps.ts", 4),)
    assert res.env_reads["WEATHER_TOKEN"] == (("src/maps.ts", 5),)
    assert res.env_reads["DENO_SECRET"] == (("src/maps.ts", 6),)
    assert res.env_reads["REQUIRED_PY_KEY"] == (("app/tools.py", 3),)
    assert res.env_reads["OPTIONAL_PY_KEY"] == (("app/tools.py", 4),)
    assert res.env_reads["FALLBACK_PY_KEY"] == (("app/tools.py", 5),)
    assert "COMMENTED_OUT_KEY" not in res.env_reads
    assert "COMMENTED_PY_KEY" not in res.env_reads

    env_finding = _finding(res, "source.env_reads")
    assert env_finding.status == "warn"
    assert ("src/maps.ts", 4) in env_finding.evidence


def test_multiple_main_files_produce_entrypoint_candidates_and_warn():
    archive = _tarball(
        {
            "pyproject.toml": (
                '[project]\nname = "multi"\n'
                "[project.optional-dependencies]\n"
                'voice = ["livekit"]\n'
                'dev = ["pytest"]\n'
            ),
            "main_cli.py": "print('cli')\n",
            "main_server.py": "print('server')\n",
        }
    )

    res = inspect_source(archive)

    assert res.has_blocker is False
    assert res.entrypoint_candidates == ("main_cli.py", "main_server.py")
    assert res.python_extras == ("dev", "voice")
    ep = _finding(res, "source.entrypoints")
    assert ep.status == "warn"
    assert ep.reason_code == "entrypoint_ambiguous"
    assert ep.fields["options"] == ["main_cli.py", "main_server.py"]


def test_subfolder_missing_or_traversal_blocks():
    archive = _tarball(
        {
            "agents/support/main.py": "print('hi')\n",
        }
    )

    ok = inspect_source(archive, subfolder="agents/support")
    assert ok.has_blocker is False

    missing = inspect_source(archive, subfolder="agents/does-not-exist")
    assert missing.has_blocker is True
    sub = _finding(missing, "source.subfolder")
    assert sub.status == "block"
    assert sub.reason_code == "source_folder_unusable"
    assert sub.attribution == "user_actionable"

    traversal = inspect_source(archive, subfolder="../etc")
    assert traversal.has_blocker is True
    assert (
        _finding(traversal, "source.subfolder").reason_code == "source_folder_unusable"
    )


@pytest.mark.parametrize(
    ("path", "subfolder"),
    [
        ("target/main.py", None),
        ("target/main.py", "target"),
        ("lib/site-packages/main.py", None),
        ("agent/site-packages/main.py", "agent"),
    ],
)
def test_source_in_a_target_or_site_packages_folder_is_not_refused(path, subfolder):
    beside = f"{subfolder}/README.md" if subfolder else "README.md"
    for files in ({path: "print('hi')\n"}, {path: "print('hi')\n", beside: "Hi\n"}):
        res = inspect_source(_tarball(files), subfolder=subfolder)

        assert res.has_blocker is False


@pytest.mark.parametrize("path", ["node_modules/pkg/index.js", "target/logo.png"])
def test_a_source_without_own_code_is_still_refused(path):
    res = inspect_source(_tarball({path: "x\n"}))

    assert res.has_blocker is True
    assert _finding(res, "source.subfolder").reason_code == "source_folder_unusable"


def test_keys_are_read_from_a_target_folder_but_not_from_installed_packages():
    from simulate.services.hosted_harness_gateway import detect_source_api_key_reads

    read = 'import os\n\nkey = os.environ["{}"]\n'
    archive = _tarball(
        {
            "target/main.py": read.format("OPENAI_API_KEY"),
            "env/lib/python3.11/site-packages/pkg/tool.py": read.format("EXA_API_KEY"),
        }
    )

    required, _optional, _nullable = detect_source_api_key_reads(archive)

    assert required == ["OPENAI_API_KEY"]


def test_inspect_source_makes_zero_network_calls(monkeypatch):
    def fail_socket(*_args, **_kwargs):
        raise AssertionError("inspect_source must never open network sockets")

    monkeypatch.setattr(socket, "socket", fail_socket)
    archive = _tarball(
        {"pyproject.toml": '[project]\nname = "a"\n', "main.py": "x = 1\n"}
    )

    res = inspect_source(archive)

    assert res.has_blocker is False
    assert "python" in res.languages


@pytest.mark.slow
def test_large_25mb_archive_finishes_under_1_5_seconds():
    # Build a ~25 MB incompressible payload inside a gzipped tarball so gzip
    # decompression + size-limit skipping genuinely exercises the <1.5 s budget.
    import random

    rng = random.Random(42)
    files: dict[str, bytes | str] = {
        "pyproject.toml": '[project]\nname = "big"\n',
        "main.py": 'import os\nKEY = os.environ["AMAP_API_KEY"]\n',
    }
    incompressible_chunk = rng.randbytes(1024 * 1024)  # 1 MB (>512 KiB scan cap)
    for idx in range(25):
        files[f"assets/blob_{idx}.bin"] = incompressible_chunk
    for idx in range(50):
        files[f"pkg/mod_{idx}.py"] = f"def fn_{idx}():\n    return {idx}\n" * 40
    archive = _tarball(files)

    started = time.monotonic()
    res = inspect_source(archive)
    elapsed = time.monotonic() - started

    assert res.has_blocker is False
    assert elapsed < 1.5, f"inspect_source took {elapsed:.3f}s (>= 1.5s)"
    assert res.elapsed_ms < 1500


_SCREENER = {
    "package.json": '{"name": "screener", "scripts": {"start": "tsx src/server.ts"}}',
    "src/server.ts": "export const serve = 1;\n",
    "src/main.ts": "export const run = 1;\n",
    "src/pipeline.ts": "export const graph = 1;\n",
    "dist/server.js": "module.exports = 1;\n",
    "README.md": "# screener\n",
}


def test_a_picked_entry_that_exists_passes_and_drops_the_ambiguity_warning():
    res = inspect_source(_tarball(_SCREENER), entry="src/pipeline.ts")

    ep = _finding(res, "source.entrypoints")
    assert ep.status == "pass"
    assert ep.reason_code is None
    check = finding_to_preflight_check(ep)
    assert check["detail"] == "The agent starts from src/pipeline.ts."
    assert res.has_blocker is False


def test_without_a_picked_entry_the_ambiguity_warning_stays():
    ep = _finding(inspect_source(_tarball(_SCREENER)), "source.entrypoints")

    assert ep.reason_code == "entrypoint_ambiguous"


def test_a_picked_entry_in_a_folder_the_walk_skips_still_counts():
    finding = entry_finding(_tarball(_SCREENER), "dist/server.js")

    assert finding.status == "pass"


@pytest.mark.parametrize(
    ("entry", "code", "detail"),
    [
        (
            "src/does-not-exist.ts",
            "entry_not_found",
            "We can't find src/does-not-exist.ts in the source.",
        ),
        (
            "Src/Server.ts",
            "entry_not_found",
            "We can't find Src/Server.ts in the source. Did you mean src/server.ts?",
        ),
        ("src", "entry_is_folder", "src is a folder, not a file."),
        ("/src/server.ts", "entry_path_invalid", None),
        ("../outside.ts", "entry_path_invalid", None),
        ("./src/server.ts", "entry_path_invalid", None),
        ("src/my agent.ts", "entry_path_invalid", None),
    ],
)
def test_a_picked_entry_that_cannot_start_the_agent_blocks(entry, code, detail):
    res = inspect_source(_tarball(_SCREENER), entry=entry)

    ep = _finding(res, "source.entrypoints")
    assert ep.status == "block"
    assert ep.reason_code == code
    assert res.has_blocker is True
    check = finding_to_preflight_check(ep)
    assert check["status"] == "block"
    assert check["fix"]
    if detail is not None:
        assert check["detail"] == detail


def test_a_picked_entry_outside_the_agents_subfolder_blocks():
    archive = _tarball(
        {
            "agents/support/package.json": '{"name": "support"}',
            "agents/support/server.ts": "export const s = 1;\n",
            "agents/billing/server.ts": "export const b = 1;\n",
        }
    )

    finding = entry_finding(archive, "agents/billing/server.ts", "agents/support")

    assert finding.status == "block"
    assert finding.reason_code == "entry_outside_folder"
    assert (
        entry_finding(archive, "agents/support/server.ts", "agents/support").status
        == "pass"
    )


def test_a_picked_entry_that_is_not_code_only_warns():
    finding = entry_finding(_tarball(_SCREENER), "README.md")

    assert finding.status == "warn"
    assert finding.reason_code == "entry_not_code"


def test_an_unreadable_archive_warns_instead_of_blocking():
    finding = entry_finding(b"not a tarball", "src/server.ts")

    assert finding.status == "warn"
    assert finding.reason_code == "entry_unverified"


def test_no_picked_entry_means_no_entry_finding():
    assert entry_finding(_tarball(_SCREENER), "") is None
    assert entry_finding(_tarball(_SCREENER), None) is None


def test_env_reads_leave_out_names_the_platform_supplies():
    archive = _tarball(
        {
            "pyproject.toml": '[project]\nname = "agent"\n',
            "app/db.py": (
                "import os\n"
                'DB = os.environ["DATABASE_URL"]\n'
                'RUN = os.environ["ALK_RUN_ID"]\n'
                'TOOLS = os.environ["TOOLS_API_URL"]\n'
                'KEY = os.environ["WEATHER_API_KEY"]\n'
            ),
        }
    )

    finding = _finding(inspect_source(archive), "source.env_reads")

    assert finding.status == "warn"
    assert finding.fields["names"] == ["WEATHER_API_KEY"]


_ALIAS_EXPANDED_MANIFEST = (
    'a: &a ["lol", "lol", "lol"]\n'
    "b: &b [*a, *a, *a]\n"
    "c: &c [*b, *b, *b]\n"
    "provider:\n  type: *c\n"
)


@pytest.mark.parametrize(
    "manifest",
    [
        _ALIAS_EXPANDED_MANIFEST,
        "provider:\n  type: retell\ndate: 2026-13-45\n",
        "provider:\n  type: retell\nnested: " + "[" * 5000 + "]" * 5000 + "\n",
        "provider: [unclosed\n",
        "provider:\n  type: 0x" + "f" * 4000 + "\n",
        "provider:\n  type: [retell]\n",
        "provider:\n  type: 42\n",
    ],
    ids=[
        "alias-expansion",
        "bad-date",
        "deep-nesting",
        "unparseable",
        "huge-hex-int",
        "list-type",
        "int-type",
    ],
)
def test_a_manifest_that_cannot_be_read_safely_adds_no_check(manifest):
    archive = _tarball({"alk.yaml": manifest})

    assert manifest_finding(archive, "alk.yaml", "vapi") is None


def test_a_manifest_with_an_anchor_but_no_alias_still_checks():
    archive = _tarball({"alk.yaml": "provider: &p\n  type: retell\n"})

    finding = manifest_finding(archive, "alk.yaml", "vapi")

    assert finding is not None
    assert finding.status == "block"


def test_monorepo_depth_3_nested_pruning_and_intermediate_subfolder_candidates():
    # Depth-3 monorepo layout (e.g. google/adk-samples contrib/<lang>/<agent>),
    # plus depth-4 (excluded), nested manifests (parent wins), and a sibling prefix.
    archive = _tarball(
        {
            "contrib/python/x/pyproject.toml": '[project]\nname = "x"\n',
            "contrib/typescript/y/package.json": '{"name": "y"}',
            "deep/one/two/three/pyproject.toml": '[project]\nname = "depth4"\n',
            "a/pyproject.toml": '[project]\nname = "parent"\n',
            "a/b/package.json": '{"name": "child"}',
            "a/b/c/pyproject.toml": '[project]\nname = "grandchild"\n',
            "a-other/pyproject.toml": '[project]\nname = "sibling"\n',
        }
    )

    root = inspect_source(archive)
    assert root.has_blocker is False
    assert root.subfolder_candidates == (
        "a",
        "a-other",
        "contrib/python/x",
        "contrib/typescript/y",
    )

    # Intermediate subfolder with no manifest of its own surfaces repo-relative
    # candidates beneath it, up to depth 3 relative to the chosen subfolder.
    contrib = inspect_source(archive, subfolder="contrib")
    assert contrib.has_blocker is False
    assert contrib.subfolder_candidates == (
        "contrib/python/x",
        "contrib/typescript/y",
    )

    contrib_py = inspect_source(archive, subfolder="contrib/python")
    assert contrib_py.has_blocker is False
    assert contrib_py.subfolder_candidates == ("contrib/python/x",)

    # Choosing an intermediate folder whose descendants include a depth-4 child
    # relative to that folder excludes the depth-4 child and prunes nested folders.
    nested_intermediate = _tarball(
        {
            "contrib/python/x/pyproject.toml": '[project]\nname = "x"\n',
            "contrib/python/x/web/package.json": '{"name": "x-web"}',
            "contrib/a/b/c/pyproject.toml": '[project]\nname = "rel-depth-3"\n',
            "contrib/a/b/c/d/pyproject.toml": '[project]\nname = "rel-depth-4"\n',
        }
    )
    scoped_contrib = inspect_source(nested_intermediate, subfolder="contrib")
    assert scoped_contrib.subfolder_candidates == (
        "contrib/a/b/c",
        "contrib/python/x",
    )

    # Once a folder that has its own manifest is selected, candidates clear even
    # when nested sub-manifests exist beneath it.
    leaf = inspect_source(nested_intermediate, subfolder="contrib/python/x")
    assert leaf.subfolder_candidates == ()

    # Root manifest still suppresses subfolder candidates regardless of depth.
    with_root = _tarball(
        {
            "contrib/python/x/pyproject.toml": '[project]\nname = "x"\n',
            "pyproject.toml": '[project]\nname = "root"\n',
        }
    )
    assert inspect_source(with_root).subfolder_candidates == ()

    # Skip directories and dot directories are also excluded under a selected subfolder.
    skip_under_subfolder = _tarball(
        {
            "contrib/python/ok/pyproject.toml": '[project]\nname = "ok"\n',
            "contrib/vendor/ignored/package.json": '{"name": "vendor"}',
            "contrib/docs/guide/pyproject.toml": '[project]\nname = "docs"\n',
            "contrib/.hidden/secret/pyproject.toml": '[project]\nname = "hidden"\n',
        }
    )
    assert inspect_source(
        skip_under_subfolder, subfolder="contrib"
    ).subfolder_candidates == ("contrib/python/ok",)

    # MAX_CANDIDATES (12) is applied after pruning nested candidates, so nested
    # sub-manifests never consume slots that belong to distinct parent agents.
    many_nested: dict[str, str] = {}
    for idx in range(13):
        name = f"agent_{idx:02d}"
        many_nested[f"{name}/pyproject.toml"] = f'[project]\nname = "{name}"\n'
        many_nested[f"{name}/web/package.json"] = f'{{"name": "{name}-web"}}'
    pruned = inspect_source(_tarball(many_nested))
    assert pruned.subfolder_candidates == tuple(f"agent_{idx:02d}" for idx in range(12))


def test_env_reads_leave_out_example_and_doc_scripts():
    archive = _tarball(
        {
            "requirements.txt": "openai\n",
            "main.py": 'import os\nKEY = os.environ["ACME_API_KEY"]\n',
            "examples/other_agent.py": 'import os\nos.environ["GROQ_API_KEY"]\n',
            "docs/quickstart.py": 'import os\nos.getenv("MISTRAL_API_KEY")\n',
        }
    )

    res = inspect_source(archive)

    assert set(res.env_reads) == {"ACME_API_KEY"}
    finding = _finding(res, "source.env_reads")
    assert finding.status == "warn"
    assert finding.fields["names"] == ["ACME_API_KEY"]
    assert finding.evidence == (("main.py", 2),)


def test_env_reads_keep_an_agent_folder_under_examples():
    archive = _tarball(
        {
            "examples/travel/pyproject.toml": '[project]\nname = "travel"\n',
            "examples/travel/main.py": 'import os\nos.environ["TRAVEL_API_KEY"]\n',
            "examples/travel/docs/demo.py": 'import os\nos.environ["DEMO_API_KEY"]\n',
        }
    )

    finding = _finding(
        inspect_source(archive, subfolder="examples/travel"), "source.env_reads"
    )

    assert finding.fields["names"] == ["TRAVEL_API_KEY"]


def test_env_reads_skips_examples_docs_and_test_files():
    archive = _tarball(
        {
            "pyproject.toml": '[project]\nname = "agent"\n',
            "agent.py": 'import os\nKEY = os.environ["ACME_API_KEY"]\n',
            "examples/other_agent.py": 'import os\nKEY = os.environ["GROQ_API_KEY"]\n',
            "docs/quickstart.py": 'import os\nKEY = os.environ["MISTRAL_API_KEY"]\n',
            "tests/test_agent.py": 'import os\nKEY = os.environ["TEST_ONLY_KEY"]\n',
        }
    )

    res = inspect_source(archive)

    assert list(res.env_reads) == ["ACME_API_KEY"]
    finding = _finding(res, "source.env_reads")
    assert finding.status == "warn"
    assert finding.fields["names"] == ["ACME_API_KEY"]


def test_java_repo_with_stray_static_js_and_helper_py_blocks_as_java():
    archive = _tarball(
        {
            "pom.xml": "<project><artifactId>spring-agent</artifactId></project>\n",
            "src/main/java/App.java": "public class App {}\n",
            "src/main/resources/static/app.js": "console.log('static');\n",
            "scripts/seed.py": "print('seed')\n",
        }
    )

    result = inspect_source(archive)

    assert result.has_blocker is True
    lang = _finding(result, "source.language")
    assert lang.status == "block"
    assert lang.reason_code == "language_unsupported"
    assert lang.attribution == "outside_scope"
    assert lang.fields["language"] == "Java"
    assert ("pom.xml", 1) in lang.evidence


def test_go_compose_repo_without_supported_service_blocks_as_go():
    archive = _tarball(
        {
            "docker-compose.yml": (
                "services:\n  app:\n    build: .\n    ports:\n      - '8080:8080'\n"
            ),
            "go.mod": "module example.com/svc\n\ngo 1.22\n",
            "main.go": "package main\n\nfunc main() {}\n",
        }
    )

    result = inspect_source(archive)

    assert result.has_blocker is True
    lang = _finding(result, "source.language")
    assert lang.status == "block"
    assert lang.reason_code == "language_unsupported"
    assert lang.attribution == "outside_scope"
    assert lang.fields["language"] == "Go"
    assert ("go.mod", 1) in lang.evidence


def test_go_dockerfile_with_stray_python_script_blocks_as_go():
    archive = _tarball(
        {
            "Dockerfile": 'FROM golang:1.22\nWORKDIR /app\nCMD ["./agent"]\n',
            "scripts/gen.py": "print('generate')\n",
        }
    )

    result = inspect_source(archive)

    assert result.has_blocker is True
    lang = _finding(result, "source.language")
    assert lang.status == "block"
    assert lang.reason_code == "language_unsupported"
    assert lang.attribution == "outside_scope"
    assert lang.fields["language"] == "Go"
    assert ("Dockerfile", 1) in lang.evidence


def test_java_dockerfile_with_tooling_package_json_blocks_as_java():
    archive = _tarball(
        {
            "pom.xml": "<project><artifactId>spring-agent</artifactId></project>\n",
            "Dockerfile": (
                'FROM eclipse-temurin:21-jre\nCMD ["java", "-jar", "app.jar"]\n'
            ),
            "package.json": '{"name": "docs-ui", "scripts": {"build": "vite build"}}',
        }
    )

    result = inspect_source(archive)

    assert result.has_blocker is True
    lang = _finding(result, "source.language")
    assert lang.status == "block"
    assert lang.reason_code == "language_unsupported"
    assert lang.fields["language"] == "Java"
    assert ("Dockerfile", 1) in lang.evidence


def test_multistage_dockerfile_ending_in_node_passes_with_go_builder():
    archive = _tarball(
        {
            "Dockerfile": (
                "FROM golang:1.22 AS builder\n"
                "RUN go build -o /out/helper .\n"
                "FROM node:20-slim\n"
                'CMD ["node", "server.js"]\n'
            ),
            "go.mod": "module example.com/helper\n",
            "package.json": '{"name": "agent", "main": "server.js"}',
            "server.js": "console.log('ready');\n",
        }
    )

    result = inspect_source(archive)

    assert result.has_blocker is False
    lang = _finding(result, "source.language")
    assert lang.status == "pass"
    assert "node" in lang.fields["languages"]


def test_picked_python_entry_passes_in_mixed_java_repo():
    archive = _tarball(
        {
            "pom.xml": "<project><artifactId>mono</artifactId></project>\n",
            "agent/main.py": "print('agent')\n",
        }
    )

    result = inspect_source(archive, entry="agent/main.py")

    assert result.has_blocker is False
    lang = _finding(result, "source.language")
    assert lang.status == "pass"
    assert "python" in lang.fields["languages"]


def test_root_setup_py_with_cmakelists_passes_as_python():
    archive = _tarball(
        {
            "setup.py": "from setuptools import setup\nsetup(name='agent')\n",
            "CMakeLists.txt": "cmake_minimum_required(VERSION 3.20)\n",
            "agent.py": "print('ready')\n",
        }
    )

    result = inspect_source(archive)

    assert result.has_blocker is False
    lang = _finding(result, "source.language")
    assert lang.status == "pass"
    assert "python" in lang.fields["languages"]


def test_oven_bun_and_multistage_node_to_alpine_dockerfiles_pass():
    bun_archive = _tarball(
        {
            "Dockerfile": 'FROM oven/bun:1\nCMD ["bun", "run", "index.ts"]\n',
            "package.json": '{"name": "bun-agent"}',
            "index.ts": "console.log('hi');\n",
        }
    )
    bun_result = inspect_source(bun_archive)
    assert bun_result.has_blocker is False
    assert _finding(bun_result, "source.language").status == "pass"

    alpine_archive = _tarball(
        {
            "Dockerfile": (
                "FROM node:20-alpine AS builder\n"
                "RUN npm ci && npm run build\n"
                "FROM alpine:3.20\n"
                'CMD ["/app/server"]\n'
            ),
            "package.json": '{"name": "node-agent"}',
        }
    )
    alpine_result = inspect_source(alpine_archive)
    assert alpine_result.has_blocker is False
    assert _finding(alpine_result, "source.language").status == "pass"


def test_lockfile_backed_package_json_wins_over_other_dockerfile_image():
    archive = _tarball(
        {
            "Dockerfile": "FROM rust:1.80-slim\nWORKDIR /app\n",
            "package.json": '{"name": "node-agent"}',
            "package-lock.json": '{"name": "node-agent", "lockfileVersion": 3}',
            "index.js": "console.log('agent');\n",
        }
    )

    result = inspect_source(archive)

    assert result.has_blocker is False
    lang = _finding(result, "source.language")
    assert lang.status == "pass"
    assert "node" in lang.fields["languages"]


def test_root_package_json_with_root_ts_or_dist_main_passes_with_gemfile():
    root_ts = _tarball(
        {
            "package.json": '{"name": "ts-agent"}',
            "index.ts": "export const run = () => 'ok';\n",
            "Gemfile": 'source "https://rubygems.org"\n',
        }
    )
    assert inspect_source(root_ts).has_blocker is False

    dist_main = _tarball(
        {
            "package.json": '{"name": "ts-agent", "main": "dist/index.js"}',
            "dist/index.js": "module.exports = {};\n",
            "src/index.ts": "export const run = () => 'ok';\n",
            "Cargo.toml": '[package]\nname = "helper"\n',
        }
    )
    assert inspect_source(dist_main).has_blocker is False

    missing_main = _tarball(
        {
            "package.json": '{"name": "rust-repo", "main": "dist/missing.js"}',
            "Cargo.toml": '[package]\nname = "rust-agent"\n',
            "src/main.rs": "fn main() {}\n",
        }
    )
    missing_res = inspect_source(missing_main)
    assert missing_res.has_blocker is True
    assert _finding(missing_res, "source.language").reason_code == (
        "language_unsupported"
    )


def test_compose_go_mock_sidecar_does_not_block_python_build_service():
    archive = _tarball(
        {
            "docker-compose.yml": (
                "services:\n"
                "  app:\n"
                "    build: ./agent\n"
                "  mock:\n"
                "    image: golang:1.22\n"
            ),
            "agent/pyproject.toml": '[project]\nname = "agent"\n',
            "agent/main.py": "print('agent')\n",
        }
    )

    result = inspect_source(archive)

    assert result.has_blocker is False
    lang = _finding(result, "source.language")
    assert lang.status == "pass"
    assert "python" in lang.fields["languages"]


def test_monorepo_root_go_mod_with_python_subfolder_offers_candidates():
    archive = _tarball(
        {
            "go.mod": "module example.com/mono\n",
            "agent/pyproject.toml": '[project]\nname = "agent"\n',
            "agent/main.py": "print('agent')\n",
        }
    )

    result = inspect_source(archive)

    assert result.has_blocker is True
    sub = _finding(result, "source.subfolder")
    assert sub.status == "block"
    assert sub.reason_code == "source_folder_unusable"
    assert sub.attribution == "user_actionable"
    assert result.subfolder_candidates == ("agent",)


def test_malformed_compose_yaml_never_crashes_inspection(monkeypatch):
    from simulate.services import harness_source_inspection as hsi

    archive = _tarball(
        {
            "docker-compose.yml": "services: [unclosed\n",
            "pyproject.toml": '[project]\nname = "agent"\n',
            "main.py": "print('ok')\n",
        }
    )

    result = inspect_source(archive)

    assert result.has_blocker is False
    assert _finding(result, "source.language").status == "pass"

    for exc in (ValueError("bad scalar"), RecursionError("max depth")):
        monkeypatch.setattr(
            hsi.yaml, "safe_load", lambda _text, _exc=exc: (_ for _ in ()).throw(_exc)
        )
        res = inspect_source(archive)
        assert res.has_blocker is False
        assert _finding(res, "source.language").status == "pass"


def test_compose_repo_with_nested_stray_ruby_file_passes():
    archive = _tarball(
        {
            "docker-compose.yml": "services:\n  app:\n    build: .\n",
            "examples/client.rb": "puts 'example'\n",
        }
    )

    result = inspect_source(archive)

    assert result.has_blocker is False
    assert _finding(result, "source.language").status == "pass"


def test_dockerfile_heredoc_from_and_subfolder_ancestor_manifest():
    heredoc = _tarball(
        {
            "Dockerfile": (
                "FROM python:3.12-slim\n"
                "RUN python - <<'EOF'\n"
                "from golang import helper\n"
                "EOF\n"
            ),
            "app.py": "print('ok')\n",
        }
    )
    assert inspect_source(heredoc).has_blocker is False

    subfolder_ancestor = _tarball(
        {
            "pyproject.toml": '[project]\nname = "workspace"\n',
            "packages/agent/main.py": "print('agent')\n",
        }
    )
    sub_res = inspect_source(subfolder_ancestor, subfolder="packages/agent")
    assert sub_res.has_blocker is False
    assert _finding(sub_res, "source.language").status == "pass"


def test_subfolder_go_mod_not_masked_by_root_or_sibling_package_json():
    archive = _tarball(
        {
            "package.json": '{"name": "monorepo-root"}',
            "services/web/package.json": '{"name": "web"}',
            "services/api/go.mod": "module example.com/api\n",
            "services/api/main.go": "package main\nfunc main() {}\n",
        }
    )

    result = inspect_source(archive, subfolder="services/api")

    assert result.has_blocker is True
    lang = _finding(result, "source.language")
    assert lang.status == "block"
    assert lang.reason_code == "language_unsupported"
    assert lang.fields["language"] == "Go"


def test_subfolder_go_sources_with_ancestor_go_mod_and_package_json_blocks_as_go():
    archive = _tarball(
        {
            "go.mod": "module example.com/mono\n",
            "package.json": '{"name": "tooling"}',
            "cmd/api/main.go": "package main\nfunc main() {}\n",
        }
    )

    result = inspect_source(archive, subfolder="cmd/api")

    assert result.has_blocker is True
    lang = _finding(result, "source.language")
    assert lang.status == "block"
    assert lang.reason_code == "language_unsupported"
    assert lang.fields["language"] == "Go"


def test_package_json_with_uncommitted_dist_and_src_ts_passes_beside_rust():
    ts_agent = _tarball(
        {
            "Cargo.toml": '[package]\nname = "helper"\n',
            "package.json": '{"name": "agent", "main": "dist/index.js"}',
            "src/index.ts": "export const run = () => 'ok';\n",
        }
    )

    result = inspect_source(ts_agent)

    assert result.has_blocker is False
    lang = _finding(result, "source.language")
    assert lang.status == "pass"
    assert "node" in lang.fields["languages"]


def test_dockerfile_herestring_and_bitshift_do_not_hide_later_from():
    archive = _tarball(
        {
            "Dockerfile": (
                "FROM python:3.12-slim AS builder\n"
                "RUN bash -c 'cat <<<EOF'\n"
                "RUN echo $((1<<BITS))\n"
                "FROM golang:1.22\n"
            ),
            "main.go": "package main\nfunc main() {}\n",
        }
    )

    result = inspect_source(archive)

    assert result.has_blocker is True
    lang = _finding(result, "source.language")
    assert lang.status == "block"
    assert lang.reason_code == "language_unsupported"
    assert lang.fields["language"] == "Go"


def test_examples_subfolder_node_agent_with_gemfile_passes():
    archive = _tarball(
        {
            "examples/my-agent/Gemfile": 'source "https://rubygems.org"\n',
            "examples/my-agent/package.json": (
                '{"name": "agent", "main": "dist/index.js"}'
            ),
            "examples/my-agent/src/index.ts": "export const run = () => 'ok';\n",
        }
    )

    result = inspect_source(archive, subfolder="examples/my-agent")

    assert result.has_blocker is False
    lang = _finding(result, "source.language")
    assert lang.status == "pass"
    assert "node" in lang.fields["languages"]


def test_config_and_static_js_beside_rust_do_not_count_as_root_node_source():
    archive = _tarball(
        {
            "Cargo.toml": '[package]\nname = "svc"\n',
            "package.json": '{"name": "tooling"}',
            "vite.config.js": "export default {};\n",
            ".eslintrc.js": "module.exports = {};\n",
            "static/app.js": "console.log('ui');\n",
        }
    )

    result = inspect_source(archive)

    assert result.has_blocker is True
    lang = _finding(result, "source.language")
    assert lang.status == "block"
    assert lang.reason_code == "language_unsupported"
    assert lang.fields["language"] == "Rust"


def test_root_tsconfig_json_counts_as_node_source_beside_rust():
    archive = _tarball(
        {
            "Cargo.toml": '[package]\nname = "helper"\n',
            "package.json": '{"name": "agent", "main": "dist/index.js"}',
            "tsconfig.json": '{"compilerOptions": {"outDir": "dist"}}',
        }
    )

    result = inspect_source(archive)

    assert result.has_blocker is False
    lang = _finding(result, "source.language")
    assert lang.status == "pass"
    assert "node" in lang.fields["languages"]


def test_capped_fallback_over_go_mod_and_dockerfile_still_blocks(monkeypatch):
    from simulate.services import harness_source_inspection as hsi

    real_archive_paths = hsi._archive_paths

    def _capped_archive_paths(raw, **kw):
        return real_archive_paths(raw, max_members=3, deadline=kw.get("deadline"))

    monkeypatch.setattr(hsi, "_archive_paths", _capped_archive_paths)

    go_mod_archive = _tarball(
        {
            "go.mod": "module example.com/svc\n",
            "package.json": '{"name": "tooling", "main": "index.js"}',
            **{f"vendor/dep_{i}.go": "package dep\n" for i in range(5)},
        }
    )
    go_res = inspect_source(go_mod_archive)
    assert go_res.has_blocker is True
    go_lang = _finding(go_res, "source.language")
    assert go_lang.status == "block"
    assert go_lang.reason_code == "language_unsupported"
    assert go_lang.fields["language"] == "Go"

    go_dist_archive = _tarball(
        {
            "go.mod": "module example.com/svc\n",
            "package.json": '{"name": "tooling", "main": "dist/index.js"}',
            **{f"vendor/dep_{i}.go": "package dep\n" for i in range(5)},
        }
    )
    go_dist_res = inspect_source(go_dist_archive)
    assert go_dist_res.has_blocker is True
    go_dist_lang = _finding(go_dist_res, "source.language")
    assert go_dist_lang.status == "block"
    assert go_dist_lang.reason_code == "language_unsupported"
    assert go_dist_lang.fields["language"] == "Go"

    dockerfile_archive = _tarball(
        {
            "Dockerfile": 'FROM golang:1.22\nCMD ["./svc"]\n',
            "package.json": '{"name": "tooling", "main": "index.js"}',
            **{f"vendor/dep_{i}.go": "package dep\n" for i in range(5)},
        }
    )
    df_res = inspect_source(dockerfile_archive)
    assert df_res.has_blocker is True
    df_lang = _finding(df_res, "source.language")
    assert df_lang.status == "block"
    assert df_lang.reason_code == "language_unsupported"
    assert df_lang.fields["language"] == "Go"

    # Skip the fallback entirely when the main scan was already truncated.
    fallback_called = False

    def _fail_if_called(*_args, **_kwargs):
        nonlocal fallback_called
        fallback_called = True
        return None

    def _truncated_scan(*_args, **kwargs):
        truncated_out = kwargs.get("truncated_out")
        if truncated_out is not None:
            truncated_out.append(True)
        yield "package.json", '{"name": "app", "main": "dist/index.js"}'

    monkeypatch.setattr(hsi, "_archive_paths", _fail_if_called)
    monkeypatch.setattr(hsi, "_source_texts", _truncated_scan)
    trunc_res = inspect_source(go_mod_archive)
    assert fallback_called is False
    assert _finding(trunc_res, "source.language").status == "pass"
