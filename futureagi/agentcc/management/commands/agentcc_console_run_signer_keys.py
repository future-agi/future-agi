"""Manage agent service deployment public keys for the console-run signer.

    manage.py agentcc_console_run_signer_keys
    manage.py agentcc_console_run_signer_keys --add --deployment D --kid K \
        --public-key=<32-byte Ed25519 public key, base64url> --operator NAME
    manage.py agentcc_console_run_signer_keys --revoke --kid K --operator NAME

This command is the sole writer of the key registry. At most two active keys
are permitted per deployment. Output lists key id, deployment, status, operator,
and timestamps, and never prints key bytes. Pass ``--public-key=<key>`` so a
base64url key starting with ``-`` is not parsed as an option flag.
"""

from __future__ import annotations

from argparse import ArgumentParser

from django.core.management.base import BaseCommand

from agentcc.models.console_run_signer_key import AgentccConsoleRunSignerKey
from agentcc.services.console_run_signer_keys import (
    SignerKeyRefused,
    add_key,
    revoke_key,
)


class Command(BaseCommand):
    help = "List, add or revoke the console-run signer's agent service keys."

    def add_arguments(self, parser: ArgumentParser) -> None:
        action = parser.add_mutually_exclusive_group()
        action.add_argument("--add", action="store_true")
        action.add_argument("--revoke", action="store_true")
        parser.add_argument("--deployment")
        parser.add_argument("--kid")
        parser.add_argument("--public-key", dest="public_key")
        parser.add_argument("--public-key-file", dest="public_key_file")
        parser.add_argument("--operator")

    def handle(self, *args: object, **options: object) -> None:
        try:
            if options["add"]:
                public_key = options["public_key"]
                public_key_file = options.get("public_key_file")
                if (
                    not public_key
                    and isinstance(public_key_file, str)
                    and public_key_file
                ):
                    try:
                        with open(public_key_file, encoding="utf-8") as fh:
                            public_key = fh.read()
                    except OSError as exc:
                        raise SignerKeyRefused(
                            f"Could not read public key file: {exc}"
                        ) from None
                row = add_key(
                    deployment=options["deployment"]
                    if isinstance(options["deployment"], str)
                    else None,
                    kid=options["kid"] if isinstance(options["kid"], str) else None,
                    public_key=public_key if isinstance(public_key, str) else None,
                    operator=options["operator"]
                    if isinstance(options["operator"], str)
                    else None,
                )
                self._print([row])
                return
            if options["revoke"]:
                row = revoke_key(
                    kid=options["kid"] if isinstance(options["kid"], str) else None,
                    operator=options["operator"]
                    if isinstance(options["operator"], str)
                    else None,
                )
                self._print([row])
                return
        except SignerKeyRefused as error:
            self.stderr.write(f"refused: {error}")
            raise SystemExit(1) from None
        self._print(
            list(
                AgentccConsoleRunSignerKey.objects.order_by("deployment", "created_at")
            )
        )

    def _print(self, rows: list[AgentccConsoleRunSignerKey]) -> None:
        for row in rows:
            status = "revoked" if row.revoked_at else "active"
            self.stdout.write(
                f"{row.kid}\t{row.deployment}\t{status}\t{row.created_by}"
                f"\t{row.created_at:%Y-%m-%dT%H:%M:%SZ}"
            )
