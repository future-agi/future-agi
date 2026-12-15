"""Regression tests for private-key redaction across diagnostics and logs.

Covers:
- Process logs sliced via ``tail -400`` leaving unmatched END half-blocks
- Authored scenario files sliced via ``head -c`` leaving unmatched BEGIN half-blocks
- ``alk_source_bridge._log_processor_failure`` redacting before tail slicing
- PGP PRIVATE KEY BLOCK, base64-wrapped PEM/PGP/PuTTY, PuTTY ``.ppk``, and
  escaped-dash headers
- Unmatched BEGIN-only and END-only half-blocks (multiline, encrypted PEM,
  log-prefixed, JSON-escaped, space-separated)
- Joined private-key blocks sharing closing/opening dashes with no newline
- Linear-time behavior on adversarial repeated headers and base64 near-misses
"""

import base64
import gzip
import json
import logging
import subprocess
import sys
import time
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone

from simulate.models.hosted_harness import HostedHarnessAttempt, HostedHarnessJob
from simulate.services import alk_source_bridge
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_diagnostics import (
    _AUTHORED_FILE_LIMIT_BYTES,
    _authored_files_command,
    _process_log_command,
    persist_ephemeral_diagnostics,
    poll_sandbox_diagnostics,
    redact_log_text,
)
from simulate.services.private_key_redaction import redact_private_keys
from simulate.services.sandbox_logs import _clean_step_name

MASK = "[REDACTED PRIVATE KEY]"
_DASH5 = "-" * 5
_ESC_DASH5 = r"\-" * 5
_DBL_ESC_DASH5 = r"\\-" * 5


def _hdr(prefix: str, kind: str, dashes: str = _DASH5) -> str:
    return f"{dashes}{prefix} {kind}{dashes}"


def _b64_lines(tag: str, count: int) -> list[str]:
    """Generate ``count`` distinct 64-char synthetic standard base64 lines."""
    raw = "".join(f"synth-{tag}-payload-{idx:04d}-" for idx in range(count * 4))
    encoded = base64.b64encode(raw.encode("ascii")).decode("ascii").rstrip("=")
    return [encoded[i : i + 64] for i in range(0, count * 64, 64)]


def _pem_block(kind: str, lines: list[str], dashes: str = _DASH5) -> str:
    return "\n".join(
        [
            _hdr("BEGIN", kind, dashes),
            *lines,
            _hdr("END", kind, dashes),
        ]
    )


def _pgp_block(lines: list[str], dashes: str = _DASH5) -> str:
    return "\n".join(
        [
            _hdr("BEGIN", "PGP PRIVATE KEY BLOCK", dashes),
            "Version: GnuPG v2",
            "Comment: synthetic test key",
            "",
            *lines,
            "=Ab12",
            _hdr("END", "PGP PRIVATE KEY BLOCK", dashes),
        ]
    )


def _putty_v2_block(pub_lines: list[str], priv_lines: list[str]) -> str:
    mac = "0123456789abcdef" * 2 + "01234567"
    return "\n".join(
        [
            "PuTTY-User-Key-File-2: ssh-rsa",
            "Encryption: none",
            "Comment: synthetic-v2",
            f"Public-Lines: {len(pub_lines)}",
            *pub_lines,
            f"Private-Lines: {len(priv_lines)}",
            *priv_lines,
            f"Private-MAC: {mac}",
        ]
    )


def _putty_v3_block(pub_lines: list[str], priv_lines: list[str]) -> str:
    mac = "fedcba9876543210" * 4
    salt = "00112233445566778899aabbccddeeff"
    return "\n".join(
        [
            "PuTTY-User-Key-File-3: ssh-ed25519",
            "Encryption: aes256-cbc",
            "Comment: synthetic-v3",
            f"Public-Lines: {len(pub_lines)}",
            *pub_lines,
            "Key-Derivation: Argon2id",
            "Argon2-Memory: 8192",
            "Argon2-Passes: 13",
            "Argon2-Parallelism: 1",
            f"Argon2-Salt: {salt}",
            f"Private-Lines: {len(priv_lines)}",
            *priv_lines,
            f"Private-MAC: {mac}",
        ]
    )


def _make_attempt(organization, workspace) -> HostedHarnessAttempt:
    now = timezone.now()
    job = HostedHarnessJob.objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=f"diag-privkey-{uuid.uuid4().hex}",
        request_digest="sha256:" + ("0" * 64),
        schema_version="v1",
        payload={},
        seed=1,
        scenario_count=1,
        artifact_level="standard",
        max_artifact_bytes=1024 * 1024,
        deadline_at=now + timedelta(hours=1),
    )
    return HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=1,
        token_hash="a" * 64,
        fence_hash="b" * 64,
        expires_at=now + timedelta(hours=1),
        provider_ref="sandbox-diag-1",
        snapshot_name="snap-diag-1",
    )


def _poll_with_outputs(
    organization,
    workspace,
    monkeypatch,
    *,
    process_output: str,
    authored_output: str,
):
    attempt = _make_attempt(organization, workspace)
    uploaded: list[bytes] = []

    class _FakeStorage:
        def put_object(self, **kwargs):
            uploaded.append(kwargs["data"].read())

    monkeypatch.setattr(
        "simulate.services.hosted_harness_diagnostics.get_storage_client",
        lambda: _FakeStorage(),
    )

    def _exec(command, **_kwargs):
        if command == _process_log_command():
            return SimpleNamespace(exit_code=0, result=process_output)
        if command == _authored_files_command():
            return SimpleNamespace(exit_code=0, result=authored_output)
        raise AssertionError(f"Unexpected sandbox command: {command}")

    sandbox = SimpleNamespace(
        process=SimpleNamespace(
            exec=_exec,
            get_session_command_logs=lambda *_a, **_kw: SimpleNamespace(
                output="entrypoint ok\n"
            ),
        )
    )
    capture = poll_sandbox_diagnostics(
        attempt,
        sandbox,
        session_id="entrypoint",
        command_id="cmd-1",
        command=SimpleNamespace(status="running", exit_code=None),
        secret_values=(),
    )
    document = json.loads(gzip.decompress(uploaded[-1]))
    return capture, document


@pytest.mark.django_db
def test_process_logs_tail_slice_redacts_unmatched_end_half_blocks(
    tmp_path,
    organization,
    workspace,
    monkeypatch,
):
    """(a) Process logs sliced by ``tail -400`` redact surviving key tails."""
    live_dir = tmp_path / "worlds" / "w0" / "agent"
    live_dir.mkdir(parents=True)

    rsa_lines = _b64_lines("proclogr", 24)
    pgp_lines = _b64_lines("proclogp", 24)
    ppk_pub = _b64_lines("proclogu", 4)
    ppk_priv = _b64_lines("proclogk", 20)

    # Position each key across the 400-line tail boundary so BEGIN is dropped.
    rsa_log = [f"prelude line {i}" for i in range(95)]
    rsa_log.extend(_pem_block("RSA PRIVATE KEY", rsa_lines).splitlines())
    rsa_log.extend(f"after rsa {i}" for i in range(385))
    (live_dir / "01-rsa.log").write_text("\n".join(rsa_log) + "\n")

    pgp_log = [f"prelude pgp {i}" for i in range(95)]
    pgp_log.extend(_pgp_block(pgp_lines).splitlines())
    pgp_log.extend(f"after pgp {i}" for i in range(385))
    (live_dir / "02-pgp.log").write_text("\n".join(pgp_log) + "\n")

    ppk_log = [f"prelude ppk {i}" for i in range(90)]
    ppk_log.extend(_putty_v2_block(ppk_pub, ppk_priv).splitlines())
    ppk_log.extend(f"after ppk {i}" for i in range(388))
    (live_dir / "03-ppk.log").write_text("\n".join(ppk_log) + "\n")

    raw_process_logs = subprocess.run(
        ["sh", "-c", _process_log_command(str(tmp_path))],
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    # Confirm the sandbox tail genuinely left unmatched END / Private-MAC tails.
    assert _hdr("BEGIN", "RSA PRIVATE KEY") not in raw_process_logs
    assert _hdr("END", "RSA PRIVATE KEY") in raw_process_logs
    assert rsa_lines[-1] in raw_process_logs
    assert pgp_lines[-1] in raw_process_logs
    assert ppk_priv[-1] in raw_process_logs

    capture, document = _poll_with_outputs(
        organization,
        workspace,
        monkeypatch,
        process_output=raw_process_logs,
        authored_output="",
    )

    stored = document["process_logs"]
    assert stored == capture.process_logs
    assert MASK in stored
    for leaked in (*rsa_lines, *pgp_lines, *ppk_priv):
        assert leaked not in stored
    assert f"===== run: {live_dir}/01-rsa.log =====" in stored
    assert f"===== run: {live_dir}/02-pgp.log =====" in stored
    assert f"===== run: {live_dir}/03-ppk.log =====" in stored
    assert "after rsa 384" in stored
    assert "after pgp 384" in stored
    assert "after ppk 387" in stored


@pytest.mark.django_db
def test_authored_files_head_slice_redacts_unmatched_begin_half_blocks(
    tmp_path,
    organization,
    workspace,
    monkeypatch,
):
    """(b) Authored scenario files sliced by ``head -c`` redact surviving key heads."""
    scenarios = tmp_path / "authoring" / "scenarios"
    for name in ("alpha", "beta", "gamma"):
        (scenarios / name).mkdir(parents=True)

    rsa_lines = _b64_lines("authrsa", 30)
    pgp_lines = _b64_lines("authpgp", 30)
    ppk_pub = _b64_lines("authpub", 3)
    ppk_priv = _b64_lines("authppk", 30)

    padding = "# " + ("a" * 77) + "\n"
    pad_prefix = padding * ((_AUTHORED_FILE_LIMIT_BYTES - 700) // len(padding))

    # Each key starts ~700 bytes before the 16 KB cap so head -c drops END.
    (scenarios / "alpha" / "setup.py").write_text(
        pad_prefix + 'KEY = """' + _pem_block("RSA PRIVATE KEY", rsa_lines) + '"""\n'
    )
    (scenarios / "alpha" / "ready.py").write_text("assert alpha_ready()\n")
    (scenarios / "beta" / "setup.py").write_text(
        pad_prefix + 'PGP = """' + _pgp_block(pgp_lines) + '"""\n'
    )
    (scenarios / "gamma" / "setup.py").write_text(
        pad_prefix + 'PPK = """' + _putty_v3_block(ppk_pub, ppk_priv) + '"""\n'
    )

    raw_authored = subprocess.run(
        ["sh", "-c", _authored_files_command(str(tmp_path), python=sys.executable)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    # Confirm head -c genuinely left unmatched BEGIN / PuTTY heads before the cap.
    assert _hdr("BEGIN", "RSA PRIVATE KEY") in raw_authored
    assert _hdr("END", "RSA PRIVATE KEY") not in raw_authored
    assert rsa_lines[0] in raw_authored
    assert pgp_lines[0] in raw_authored
    assert ppk_priv[0] in raw_authored

    capture, document = _poll_with_outputs(
        organization,
        workspace,
        monkeypatch,
        process_output="worker ok\n",
        authored_output=raw_authored,
    )

    stored = document["authored_files"]
    assert stored == capture.authored_files
    assert MASK in stored
    for leaked in (*rsa_lines, *pgp_lines, *ppk_priv):
        assert leaked not in stored
    assert "assert alpha_ready()" in stored


@pytest.mark.django_db
def test_alk_source_bridge_redacts_private_key_and_tokens_before_stderr_tail(
    settings,
    monkeypatch,
    caplog,
):
    """(c) ``alk_source_bridge._log_processor_failure`` redacts full stderr first."""
    settings.ALK_HARNESS_SANDBOX_URL = ""
    monkeypatch.setattr(alk_source_bridge, "_alk_source_overlay", lambda: None)
    caplog.set_level(logging.WARNING, logger=alk_source_bridge.__name__)

    key_lines = _b64_lines("alkstderr", 20)
    key_text = _pem_block("RSA PRIVATE KEY", key_lines)
    # Place the key across the -STDERR_TAIL_CHARS boundary.
    tail_pad = "z" * (alk_source_bridge.STDERR_TAIL_CHARS - 250)
    stderr_key = ("p" * 2000) + "\n" + key_text + "\n" + tail_pad + "\nfinal-key-line"

    # Also place a non-key Bearer token and URL password across -STDERR_TAIL_CHARS
    # so their prefixes sit before the boundary and secret bodies sit after it.
    bearer_secret = "tok_boundary_secret_value_9876543210"
    url_secret = "db_boundary_pass_value_9876543210"
    url_suffix = "@db.internal:5432/app\n"
    tail_after_bearer = "w" * (
        alk_source_bridge.STDERR_TAIL_CHARS - len(bearer_secret) - 2
    )
    stderr_bearer = (
        ("a" * 2000)
        + "Authorization: Bearer "
        + bearer_secret
        + "\n"
        + tail_after_bearer
    )
    tail_after_url = "u" * (
        alk_source_bridge.STDERR_TAIL_CHARS - len(url_secret) - len(url_suffix) - 2
    )
    stderr_url = (
        ("b" * 2000) + "\npostgres://admin:" + url_secret + url_suffix + tail_after_url
    )

    # Confirm the raw tails slice off the headers/prefixes before each secret.
    tail_chars = alk_source_bridge.STDERR_TAIL_CHARS
    assert _hdr("BEGIN", "RSA PRIVATE KEY") not in stderr_key[-tail_chars:]
    assert "Bearer " not in stderr_bearer[-tail_chars:]
    assert "postgres://" not in stderr_url[-tail_chars:]

    for stderr_text in (stderr_key, stderr_bearer, stderr_url):
        run_obj = SimpleNamespace(exit_code=2, stderr=stderr_text)
        sandbox = SimpleNamespace(
            fs=SimpleNamespace(
                upload_file=lambda _d, _p: None,
                download_file=lambda _p, _t: b"",
            ),
            process=SimpleNamespace(
                exec=lambda _c, env=None, timeout=0, _r=run_obj: _r
            ),
            delete=lambda: None,
        )
        provider = SimpleNamespace(
            runtime_name="test-runtime",
            create_timeout_seconds=5,
            create=lambda _spec, timeout, _s=sandbox: _s,
        )
        monkeypatch.setattr(
            alk_source_bridge, "get_sandbox_provider", lambda _p=provider: _p
        )
        with pytest.raises(HostedHarnessError):
            alk_source_bridge.execute_source_request(
                {"version": "environment-sources.request.v1", "operation": "prepare"}
            )

    messages = [
        rec.getMessage()
        for rec in caplog.records
        if rec.getMessage().startswith("Environment source processor failed")
    ]
    assert len(messages) == 3

    key_msg, bearer_msg, url_msg = messages
    for line in key_lines:
        assert line not in key_msg
    assert "final-key-line" in key_msg

    assert bearer_secret not in bearer_msg
    assert "[REDACTED]" in bearer_msg

    assert url_secret not in url_msg
    assert "@db.internal:5432/app" in url_msg


def test_pgp_private_key_block_full_and_half_blocks_are_redacted():
    """(d) PGP PRIVATE KEY BLOCK matches in full, BEGIN-only, and END-only forms."""
    lines = _b64_lines("pgpforms", 8)
    full = f"before\n{_pgp_block(lines)}\nafter"
    redacted_full = redact_log_text(full)
    assert redacted_full == f"before\n{MASK}\nafter"

    begin_only = "\n".join(
        [
            "before pgp begin",
            _hdr("BEGIN", "PGP PRIVATE KEY BLOCK"),
            "Version: GnuPG v2",
            "Comment: synthetic",
            "",
            *lines[:4],
            "worker ready",
        ]
    )
    redacted_begin = redact_log_text(begin_only)
    assert MASK in redacted_begin
    for line in lines[:4]:
        assert line not in redacted_begin
    assert "before pgp begin" in redacted_begin
    assert "worker ready" in redacted_begin

    end_only = "\n".join(
        [
            "before pgp end",
            "Version: GnuPG v2",
            "",
            *lines[4:],
            "=Ab12",
            _hdr("END", "PGP PRIVATE KEY BLOCK"),
            "worker ready",
        ]
    )
    redacted_end = redact_log_text(end_only)
    assert MASK in redacted_end
    for line in lines[4:]:
        assert line not in redacted_end
    assert "=Ab12" not in redacted_end
    assert "before pgp end" in redacted_end
    assert "worker ready" in redacted_end


def test_base64_wrapped_private_keys_are_redacted_and_public_certs_survive():
    """(d) Base64-wrapped PEM/PGP/PuTTY keys match across offsets and shapes."""
    rsa_pem = _pem_block("RSA PRIVATE KEY", _b64_lines("b64rsa", 6)) + "\n"
    pgp_pem = _pgp_block(_b64_lines("b64pgp", 6)) + "\n"
    ppk_text = _putty_v2_block(_b64_lines("b64pub", 2), _b64_lines("b64prv", 4)) + "\n"

    # Standard single-line K8s Secret / env shape across all 3 byte offsets.
    for pad in ("", " ", "\n\n"):
        encoded = base64.b64encode((pad + rsa_pem).encode()).decode()
        line = f"KUBE_TLS_KEY={encoded} ok"
        redacted = redact_log_text(line)
        assert redacted == f"KUBE_TLS_KEY={MASK} ok"

    # URL-safe base64, PGP, and PuTTY wrapped in base64.
    for payload in (rsa_pem, pgp_pem, ppk_text):
        urlsafe = base64.urlsafe_b64encode(payload.encode()).decode()
        redacted = redact_log_text(f'{{"blob": "{urlsafe}"}}')
        assert redacted == f'{{"blob": "{MASK}"}}'

    # Multiline 76-char wrapped base64 (both padded and unpadded mod-3 == 0).
    for extra in ("", "a", "ab"):
        raw_bytes = (rsa_pem + extra).encode()
        wrapped = base64.encodebytes(raw_bytes).decode().strip()
        sample = f"before\n{wrapped}\nworker_finished_cleanly"
        redacted = redact_log_text(sample)
        assert redacted == f"before\n{MASK}\nworker_finished_cleanly"

    # JSON-escaped multiline wrapped base64 on one line.
    wrapped_lines = base64.encodebytes(rsa_pem.encode()).decode().strip().splitlines()
    json_wrapped = "\\n".join(wrapped_lines)
    redacted_json = redact_log_text(f'{{"pem": "{json_wrapped}"}}')
    assert redacted_json == f'{{"pem": "{MASK}"}}'

    # Head-sliced and tail-sliced (non-mod-4 offset) base64-wrapped PEM.
    full_b64 = base64.b64encode(rsa_pem.encode()).decode()
    head_slice = full_b64[:140]
    tail_slice = full_b64[101:]
    assert redact_log_text(f"head={head_slice} end") == f"head={MASK} end"
    assert redact_log_text(f"tail={tail_slice} end") == f"tail={MASK} end"

    # Public certificates and public keys wrapped in base64 must remain intact.
    pub_cert = (
        f"{_DASH5}BEGIN CERTIFICATE{_DASH5}\n"
        + "\n".join(_b64_lines("pubcert", 4))
        + f"\n{_DASH5}END CERTIFICATE{_DASH5}\n"
    )
    pub_key = (
        f"{_DASH5}BEGIN PUBLIC KEY{_DASH5}\n"
        + "\n".join(_b64_lines("pubkey", 3))
        + f"\n{_DASH5}END PUBLIC KEY{_DASH5}\n"
    )
    for public_pem in (pub_cert, pub_key):
        pub_b64 = base64.b64encode(public_pem.encode()).decode()
        text = f"CERT={pub_b64}"
        assert redact_log_text(text) == text


def test_putty_ppk_full_half_and_escaped_blocks_are_redacted():
    """(d) PuTTY ``.ppk`` v2/v3 full, head-sliced, mid-sliced, tail-sliced, escaped."""
    pub = _b64_lines("ppkpub", 2)
    priv = _b64_lines("ppkpriv", 6)

    for full_ppk in (_putty_v2_block(pub, priv), _putty_v3_block(pub, priv)):
        redacted = redact_log_text(f"before\n{full_ppk}\nafter")
        assert redacted == f"before\n{MASK}\nafter"

    # Head-sliced PuTTY (no Private-MAC).
    head_lines = _putty_v2_block(pub, priv).splitlines()[:-2]
    redacted_head = redact_log_text("start\n" + "\n".join(head_lines) + "\nnext line")
    assert MASK in redacted_head
    for line in priv[:-1]:
        assert line not in redacted_head
    assert "next line" in redacted_head

    # Mid-sliced PuTTY starting at Private-Lines.
    mid_block = "\n".join(
        [
            "before",
            f"Private-Lines: {len(priv)}",
            *priv,
            "after mid",
        ]
    )
    redacted_mid = redact_log_text(mid_block)
    assert MASK in redacted_mid
    for line in priv:
        assert line not in redacted_mid
    assert "after mid" in redacted_mid

    # Tail-sliced PuTTY keeping only trailing base64 lines and Private-MAC.
    mac = "0123456789abcdef" * 2 + "01234567"
    tail_block = "\n".join(
        [
            "before tail",
            *priv[3:],
            f"Private-MAC: {mac}",
            "after tail",
        ]
    )
    redacted_tail = redact_log_text(tail_block)
    assert redacted_tail == f"before tail\n{MASK}\nafter tail"

    # JSON-escaped single-line PuTTY block.
    escaped_ppk = "\\n".join(_putty_v2_block(pub, priv).splitlines())
    redacted_esc = redact_log_text(f'{{"ppk": "{escaped_ppk}"}}')
    assert redacted_esc == f'{{"ppk": "{MASK}"}}'


def test_escaped_dash_headers_full_and_half_blocks_are_redacted():
    """(d) Backslash-escaped dashes in PEM and PGP headers are redacted."""
    lines = _b64_lines("escdash", 5)

    for dashes in (_ESC_DASH5, _DBL_ESC_DASH5):
        full = f"before\n{_pem_block('RSA PRIVATE KEY', lines, dashes)}\nafter"
        assert redact_log_text(full) == f"before\n{MASK}\nafter"

        full_pgp = f"before\n{_pgp_block(lines, dashes)}\nafter"
        assert redact_log_text(full_pgp) == f"before\n{MASK}\nafter"

    begin_only = (
        f"before\n{_hdr('BEGIN', 'EC PRIVATE KEY', _ESC_DASH5)}\n"
        + "\n".join(lines[:3])
        + "\nafter"
    )
    redacted_begin = redact_log_text(begin_only)
    assert MASK in redacted_begin
    for line in lines[:3]:
        assert line not in redacted_begin
    assert "after" in redacted_begin

    end_only = (
        "before\n"
        + "\n".join(lines[2:])
        + f"\n{_hdr('END', 'EC PRIVATE KEY', _ESC_DASH5)}\nafter"
    )
    redacted_end = redact_log_text(end_only)
    assert redacted_end == f"before\n{MASK}\nafter"


def test_begin_only_and_end_only_half_blocks_preserve_surrounding_logs():
    """Unmatched BEGIN and END half-blocks redact key lines across log shapes."""
    lines = _b64_lines("halfblk", 6)

    # Encrypted PEM BEGIN-only with Proc-Type / DEK-Info and blank separator.
    encrypted_begin = "\n".join(
        [
            "before encrypted",
            _hdr("BEGIN", "RSA PRIVATE KEY"),
            "Proc-Type: 4,ENCRYPTED",
            "DEK-Info: AES-128-CBC,0123456789ABCDEF0123456789ABCDEF",
            "",
            *lines[:4],
            "done",
            "ERROR",
            "Traceback",
            "worker ready",
        ]
    )
    redacted_enc = redact_log_text(encrypted_begin)
    assert MASK in redacted_enc
    for line in lines[:4]:
        assert line not in redacted_enc
    for kept in ("before encrypted", "done", "ERROR", "Traceback", "worker ready"):
        assert kept in redacted_enc

    # Log-prefixed END-only half-block.
    prefixed_end = "\n".join(
        [
            "2026-12-11T09:00:00Z INFO starting",
            *[f"2026-12-11T09:00:01Z {line}" for line in lines[2:]],
            f"2026-12-11T09:00:02Z {_hdr('END', 'OPENSSH PRIVATE KEY')}",
            "2026-12-11T09:00:03Z INFO finished",
        ]
    )
    redacted_pref = redact_log_text(prefixed_end)
    assert MASK in redacted_pref
    for line in lines[2:]:
        assert line not in redacted_pref
    assert "2026-12-11T09:00:00Z INFO starting" in redacted_pref
    assert "2026-12-11T09:00:03Z INFO finished" in redacted_pref

    # JSON-escaped \n BEGIN-only and END-only half-blocks.
    esc_begin = (
        '{"k": "'
        + _hdr("BEGIN", "RSA PRIVATE KEY")
        + "\\n"
        + "\\n".join(lines[:3])
        + '"}'
    )
    assert redact_log_text(esc_begin) == f'{{"k": "{MASK}"}}'

    esc_end = (
        '{"k": "'
        + "\\n".join(lines[3:])
        + "\\n"
        + _hdr("END", "RSA PRIVATE KEY")
        + '"}'
    )
    assert redact_log_text(esc_end) == f'{{"k": "{MASK}"}}'

    # Space-separated inline half-blocks (e.g. flattened single-line logs).
    inline_begin = f"msg {_hdr('BEGIN', 'PRIVATE KEY')} {lines[0]} {lines[1]} after"
    assert redact_log_text(inline_begin) == f"msg {MASK} after"

    inline_end = f"msg {lines[2]} {lines[3]} {_hdr('END', 'PRIVATE KEY')} after"
    assert redact_log_text(inline_end) == f"msg {MASK} after"


def test_joined_dash_private_key_blocks_redact_all_keys():
    """Adjacent private-key blocks sharing dashes with no newline redact every key."""
    key1 = _b64_lines("joinone", 3)
    key2 = _b64_lines("jointwo", 3)
    key3 = _b64_lines("jointhree", 3)

    # Exact 5-dash share: -----END RSA PRIVATE KEY-----BEGIN RSA PRIVATE KEY-----
    joined_two = (
        "before\n"
        + _hdr("BEGIN", "RSA PRIVATE KEY")
        + "\n"
        + "\n".join(key1)
        + "\n"
        + f"{_DASH5}END RSA PRIVATE KEY{_DASH5}BEGIN RSA PRIVATE KEY{_DASH5}\n"
        + "\n".join(key2)
        + "\n"
        + _hdr("END", "RSA PRIVATE KEY")
        + "\nafter"
    )
    assert redact_log_text(joined_two) == f"before\n{MASK}\nafter"

    # Three chained blocks sharing dashes across different key types.
    joined_three = (
        "head\n"
        + _hdr("BEGIN", "RSA PRIVATE KEY")
        + "\n"
        + "\n".join(key1)
        + "\n"
        + f"{_DASH5}END RSA PRIVATE KEY{_DASH5}BEGIN EC PRIVATE KEY{_DASH5}\n"
        + "\n".join(key2)
        + "\n"
        + f"{_DASH5}END EC PRIVATE KEY{_DASH5}BEGIN PRIVATE KEY{_DASH5}\n"
        + "\n".join(key3)
        + "\n"
        + _hdr("END", "PRIVATE KEY")
        + "\ntail"
    )
    assert redact_log_text(joined_three) == f"head\n{MASK}\ntail"

    # Partial dash overlap (7 dashes between END and BEGIN).
    partial_overlap = (
        "pre\n"
        + _hdr("BEGIN", "RSA PRIVATE KEY")
        + "\n"
        + "\n".join(key1)
        + "\n"
        + f"{_DASH5}END RSA PRIVATE KEY-------BEGIN RSA PRIVATE KEY{_DASH5}\n"
        + "\n".join(key2)
        + "\n"
        + _hdr("END", "RSA PRIVATE KEY")
        + "\npost"
    )
    assert redact_log_text(partial_overlap) == f"pre\n{MASK}\npost"

    # Escaped-dash shared junction and PGP shared junction.
    escaped_joined = (
        "pre\n"
        + _hdr("BEGIN", "RSA PRIVATE KEY", _ESC_DASH5)
        + "\n"
        + "\n".join(key1)
        + "\n"
        + f"{_ESC_DASH5}END RSA PRIVATE KEY{_ESC_DASH5}"
        + f"BEGIN RSA PRIVATE KEY{_ESC_DASH5}\n"
        + "\n".join(key2)
        + "\n"
        + _hdr("END", "RSA PRIVATE KEY", _ESC_DASH5)
        + "\npost"
    )
    assert redact_log_text(escaped_joined) == f"pre\n{MASK}\npost"

    pgp_joined = (
        "pre\n"
        + _hdr("BEGIN", "PGP PRIVATE KEY BLOCK")
        + "\n"
        + "\n".join(key1)
        + "\n"
        + f"{_DASH5}END PGP PRIVATE KEY BLOCK{_DASH5}"
        + f"BEGIN PGP PRIVATE KEY BLOCK{_DASH5}\n"
        + "\n".join(key2)
        + "\n"
        + _hdr("END", "PGP PRIVATE KEY BLOCK")
        + "\npost"
    )
    assert redact_log_text(pgp_joined) == f"pre\n{MASK}\npost"

    # Shared-dash second BEGIN with no closing END (half-block after joined key).
    joined_then_half = (
        "pre\n"
        + _hdr("BEGIN", "RSA PRIVATE KEY")
        + "\n"
        + "\n".join(key1)
        + "\n"
        + f"{_DASH5}END RSA PRIVATE KEY{_DASH5}BEGIN RSA PRIVATE KEY{_DASH5}\n"
        + "\n".join(key2)
        + "\nworker ready"
    )
    redacted_half = redact_log_text(joined_then_half)
    assert redacted_half == f"pre\n{MASK}\nworker ready"


@pytest.mark.django_db
def test_ephemeral_diagnostics_and_step_name_redact_before_slicing(
    organization,
    monkeypatch,
):
    """Ephemeral diagnostics and step names redact half-blocks and base64 keys."""
    stored_objects: dict[str, bytes] = {}

    class _FakeStorage:
        def put_object(self, **kwargs):
            stored_objects[kwargs["object_name"]] = kwargs["data"].read()

    monkeypatch.setattr(
        "simulate.services.hosted_harness_diagnostics.get_storage_client",
        lambda: _FakeStorage(),
    )

    lines = _b64_lines("ephem", 5)
    b64_pem = base64.b64encode(
        (_pem_block("RSA PRIVATE KEY", lines) + "\n").encode()
    ).decode()
    raw_entry = "\n".join(
        [
            "starting scan",
            _hdr("BEGIN", "RSA PRIVATE KEY"),
            *lines[:3],
            f"TLS={b64_pem}",
            "scan ok",
        ]
    )
    raw_proc = "\n".join(
        [
            *lines[2:],
            _hdr("END", "RSA PRIVATE KEY"),
            "proc ok",
        ]
    )

    meta = persist_ephemeral_diagnostics(
        scope="scan",
        organization_id=organization.id,
        resource_id=str(uuid.uuid4()),
        sandbox_id="sbx-ephem-1",
        entrypoint_log=raw_entry,
        process_logs=raw_proc,
        exit_code=0,
        command_status="finished",
        secret_values=(),
    )
    assert meta is not None
    doc = json.loads(gzip.decompress(stored_objects[meta["object_key"]]))
    for line in lines:
        assert line not in doc["entrypoint_log"]
        assert line not in doc["process_logs"]
    assert b64_pem[:32] not in doc["entrypoint_log"]
    assert "scan ok" in doc["entrypoint_log"]
    assert "proc ok" in doc["process_logs"]

    step = _clean_step_name(f"Load key {b64_pem} " + ("s" * 200))
    assert b64_pem[:32] not in step
    assert MASK in step


def test_private_key_redaction_runs_in_linear_time_on_adversarial_inputs():
    """Repeated unmatched headers and base64 near-misses stay linear."""
    begin_hdr = _hdr("BEGIN", "PRIVATE KEY")
    end_hdr = _hdr("END", "PRIVATE KEY")

    many_begins = f"{begin_hdr}\n" * 5000 + ("x" * 1_000_000)
    t0 = time.perf_counter()
    res_begins = redact_log_text(many_begins)
    assert time.perf_counter() - t0 < 5.0
    assert MASK in res_begins

    many_ends = ("x" * 1_000_000) + f"\n{end_hdr}" * 5000
    t1 = time.perf_counter()
    res_ends = redact_log_text(many_ends)
    assert time.perf_counter() - t1 < 5.0
    assert MASK in res_ends

    many_b64_triggers = "LS0tLS1CRUdJ" * 20_000
    t2 = time.perf_counter()
    res_b64 = redact_log_text(many_b64_triggers)
    assert time.perf_counter() - t2 < 5.0
    assert res_b64 == many_b64_triggers


def test_unmatched_headers_on_one_long_line_stay_linear():
    """Many unmatched headers on a single physical line do not rescan the line.

    ``tail -400`` bounds lines, not their length, so one log line can hold
    thousands of headers.
    """
    begin_hdr = _hdr("BEGIN", "RSA PRIVATE KEY")
    units = {
        "begin": f"x {begin_hdr} !",
        "escaped begin": f"x {begin_hdr}\\n !",
        "quoted begin": f"x '{begin_hdr}' !",
        "putty start": "x Private-Lines: 1 !",
        "base64 trigger": "LS0tLS1CRUdJ !",
    }
    for name, unit in units.items():
        text = unit * 80_000 + "\n"
        started = time.perf_counter()
        redact_private_keys(text)
        elapsed = time.perf_counter() - started
        assert elapsed < 5.0, f"{name}: {elapsed:.2f}s"


def _concat_literal(lines: list[str], indent: str = "    ") -> str:
    """One ``"<line>\\n"`` string literal per physical line, as in a .py file."""
    return "".join(f'{indent}"{line}\\n"\n' for line in lines)


def test_quoted_literal_half_blocks_are_redacted():
    """Half-blocks written as multi-line string literals redact every body line."""
    lines = _b64_lines("quoted", 10)
    begin_hdr = _hdr("BEGIN", "RSA PRIVATE KEY")
    end_hdr = _hdr("END", "RSA PRIVATE KEY")

    shapes = {
        "concatenated BEGIN-only": (
            "KEY = (\n" + _concat_literal([begin_hdr, *lines]) + '    "MIIEow'
        ),
        "list BEGIN-only": (
            "KEYS = [\n"
            + "".join(f'    "{line}",\n' for line in [begin_hdr, *lines])
            + '    "MIIEow'
        ),
        "quote-closed BEGIN line": (
            f"k = '{begin_hdr}'\n" + "\n".join(lines) + "\nprint('done')\n"
        ),
        "concatenated END-only": (
            _concat_literal([*lines, end_hdr]) + ")\nprint('done')\n"
        ),
    }
    for name, text in shapes.items():
        redacted = redact_log_text(text)
        assert MASK in redacted, name
        for line in lines:
            assert line not in redacted, name

    # Lines after the literal survive, including quoted plain words.
    closed = (
        "KEY = (\n"
        + _concat_literal([begin_hdr, *lines[:3]])
        + ')\n"done\\n"\nprint("ok")\n'
    )
    redacted_closed = redact_log_text(closed)
    for line in lines[:3]:
        assert line not in redacted_closed
    assert '"done\\n"' in redacted_closed
    assert 'print("ok")' in redacted_closed


@pytest.mark.django_db
def test_authored_files_head_slice_redacts_concatenated_literal_key(
    tmp_path,
    organization,
    workspace,
    monkeypatch,
):
    """(b) ``head -c`` cutting a key held in concatenated literals leaks no line."""
    scenario = tmp_path / "authoring" / "scenarios" / "delta"
    scenario.mkdir(parents=True)
    key_lines = _b64_lines("authconcat", 30)

    padding = "# " + ("a" * 77) + "\n"
    # Start the key ~700 bytes before the cap; the odd extra bytes put the
    # cut in the middle of a literal line.
    pad_prefix = padding * ((_AUTHORED_FILE_LIMIT_BYTES - 700) // len(padding))
    pad_prefix += "#" * 33 + "\n"
    (scenario / "setup.py").write_text(
        pad_prefix
        + "KEY = (\n"
        + _concat_literal([_hdr("BEGIN", "RSA PRIVATE KEY"), *key_lines])
        + f'    "{_hdr("END", "RSA PRIVATE KEY")}\\n"\n'
        + ")\n"
    )
    (scenario / "ready.py").write_text("assert delta_ready()\n")

    raw_authored = subprocess.run(
        ["sh", "-c", _authored_files_command(str(tmp_path), python=sys.executable)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    assert _hdr("BEGIN", "RSA PRIVATE KEY") in raw_authored
    assert _hdr("END", "RSA PRIVATE KEY") not in raw_authored
    assert key_lines[0] in raw_authored
    cut_line = raw_authored.split("\n[truncated after", 1)[0].rsplit("\n", 1)[-1]
    assert not cut_line.endswith('\\n"'), "cut should land mid-line"

    capture, document = _poll_with_outputs(
        organization,
        workspace,
        monkeypatch,
        process_output="worker ok\n",
        authored_output=raw_authored,
    )

    stored = document["authored_files"]
    assert stored == capture.authored_files
    assert MASK in stored
    for leaked in key_lines:
        assert leaked not in stored
    assert "assert delta_ready()" in stored
