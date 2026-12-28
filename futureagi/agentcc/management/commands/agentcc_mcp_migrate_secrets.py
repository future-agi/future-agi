"""Move every plaintext MCP secret out of org configs into the MCP credential
vault. No migration does this move: run ``--apply`` once, after the release is
deployed everywhere, then ``--check``. Until then a gateway with Redis lists
no tools for a server whose token is still in its org config.

    python manage.py agentcc_mcp_migrate_secrets [--apply | --check]
        [--org <uuid>] [--servers-before <ISO datetime>]
    python manage.py agentcc_mcp_migrate_secrets --remove-kept [--org <uuid>] [--apply]

``--remove-kept`` deletes the values an earlier build's migration kept: an inline value the
vault does not accept, or one under a server id too long for the vault, stored
as a revoked shared credential that is never sent and never referenced, its
label starting ``KEPT_LABEL``. Without ``--apply`` it counts them per org and
deletes nothing; with it, it deletes exactly those rows, per org under the
org's config lock. Output names orgs and counts, never a value. Deleting an org
deletes its kept values with it (the credential's organization foreign key
cascades).

With neither flag it is a dry run: it
reports, per org, what ``--apply`` would store, revoke, rewrite and remove,
and writes nothing. ``--apply`` migrates, as below.

Every config version is read, the active one and its history, soft-deleted
versions included: a secret in any of them is a secret in the database. An
inline value is read as the push sent it (``org_config_secrets.
clear_mcp_secrets``): the release line's NG-01 ``enc::`` ciphertext is
decrypted, and a token this deployment cannot decrypt counts as a value the
gateway never sent. Per org, under its config lock:

- Each server's secret goes into the vault once. The vault keeps a credential
  the org already has when the active version sends it (references it with
  state active); an active one no config sends (a save disconnected it) is
  revoked, as create() does, and never bound to an entry. Otherwise the
  active version's secret is stored, else the newest version's, bound to the
  origin of the URL its server has in that version. Only a secret the active
  version's own entry holds becomes an active credential (one the gateway
  sent, or a connector's own key, which a push leaves out until it is in the
  vault); a server whose only usable secret is in older versions (it was
  removed, or the active entry's auth was removed or is one the gateway never
  sent) gets a revoked one, as remove-mcp-server leaves it. So does a secret of
  the active version that the gateway would refuse for its server, with every
  push of that org (``vault.unplaceable``, by the catalog that ships with the
  app): the run names the server, to remove and add again. If that secret is an
  ``auth``, which works today, the org is not migrated and a person decides.
  Older values a newer one superseded, and values the gateway never sent
  (``auth`` of type none, an api_key with no header), are removed and counted,
  not stored.
- Each entry that held a usable secret gets a reference to its server's
  credential in place of the secret (``credential {mode, credential_id,
  state}``, ``state`` the credential's status); an entry whose secret was
  never sent loses it and gets no reference, so a server left without auth
  stays without auth. The active version is written again through the config
  writer as a new version and pushed; if the writer refuses it for another
  reason, it is rewritten in place, so no secret stays.
- An org that had MCP servers before the vault existed also gets
  ``mcp.access.default: allow`` (M10's compatibility rule) unless it states a
  default. "Before" means that a server of the active config is also in a
  config version created before the vault's migration
  (``prism.0042_agentcc_mcp_credential``, or the older ``VAULT_MIGRATIONS``
  when it never ran) was applied, or before ``--servers-before``: under any id
  with the same URL, or under the same id with the same scheme, host and port.
  A server without a readable URL never counts. A run never opens access for an
  org whose servers were all added after the vault. Each run prints the date it
  uses and its source, and the dry run names each org that has none of its old
  servers left.
- Every older version is rewritten in place the same way.

Running ``--apply`` again changes nothing. ``--check`` changes nothing and
exits 1 while anything is unmigrated: a plaintext MCP secret in any version,
or an org whose access default ``--apply`` would still set. Output names orgs and
versions, never a value. It names a server only when it must be added again,
and with ``--org``: the path of each secret, and the full text of a refusal.
"""

import hashlib
from typing import NamedTuple

from django.core.management.base import BaseCommand, CommandError
from django.db import DataError, transaction
from django.db.migrations.recorder import MigrationRecorder
from django.utils.dateparse import parse_datetime

from accounts.models import Organization
from agentcc.models.mcp_credential import AgentccMCPCredential
from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services import mcp_credentials as vault
from agentcc.services.config_push import OrgConfigRejected, lock_org_payload
from agentcc.services.org_config_secrets import clear_mcp_secrets
from agentcc.services.org_config_writer import (
    GATEWAY_SYNC_FAILED,
    lock_org,
    write_config_version_with,
)

Status = vault.Status
DESCRIPTION = "Move MCP secrets into the MCP credential vault"
LABEL = "Moved from the org config"
VAULT_MIGRATION = ("prism", "0042_agentcc_mcp_credential")
VAULT_MIGRATIONS = (
    VAULT_MIGRATION,
    ("prism", "0035_gateway_v2_control_plane"),
    ("prism", "0035_mcp_credential"),
)
# The label prefix of a value kept as a revoked unreferenced credential.
KEPT_LABEL = "Kept from the org config, not accepted by the vault, never sent"
MAX_VAULT_SERVER_ID_LENGTH = 64


def _kept_server_id(server_id: str) -> str:
    """Deterministic <=64-char server_id for revoked kept credentials."""
    digest = hashlib.sha256(server_id.encode("utf-8")).hexdigest()[:59]
    return f"kept-{digest}"


class Command(BaseCommand):
    help = (
        "Move plaintext MCP secrets from org configs into the credential vault. "
        "Run it with --apply after the release is deployed everywhere. It also "
        "sets mcp.access.default=allow for orgs with MCP servers from before the "
        "vault: see --servers-before, and run it without a flag first."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--apply",
            action="store_true",
            help=(
                "Migrate. Without it the command is a dry run: it reports what "
                "--apply would do and writes nothing."
            ),
        )
        parser.add_argument(
            "--check",
            action="store_true",
            help=(
                "Change nothing; exit 1 while anything is unmigrated: an MCP "
                "secret in any config version, or an access default --apply "
                "would set."
            ),
        )
        parser.add_argument(
            "--remove-kept",
            action="store_true",
            help=(
                "Delete the values an earlier migration kept as revoked credentials "
                "(never sent). Without --apply, count them and delete nothing."
            ),
        )
        parser.add_argument(
            "--org",
            help=(
                "Only this organization id. Only then does the output name servers: "
                "--check prints the path of each secret, and --apply the full text "
                "of a refusal."
            ),
        )
        parser.add_argument(
            "--servers-before",
            help=(
                "ISO datetime: orgs that still have an MCP server from a config "
                "version created before it get mcp.access.default=allow, unless "
                "they state a default. Default: when the vault's migration was "
                "applied. An early date, such as 2020-01-01T00:00:00+00:00, moves "
                "the secrets and opens nothing; give --check the same date, or it "
                "still asks for the access default."
            ),
        )

    def handle(self, *args, **options):
        if options["apply"] and options["check"]:
            raise CommandError("--apply and --check cannot be combined")
        if options["remove_kept"]:
            if options["check"] or options["servers_before"]:
                raise CommandError("--remove-kept takes only --org and --apply")
            return self._remove_kept(options["org"], options["apply"])
        versions = AgentccOrgConfig._base_manager.all()
        if options["org"]:
            versions = versions.filter(organization_id=options["org"])
        self.one_org = bool(options["org"])
        cutoff, source = _cutoff(options["servers_before"])
        self.stdout.write(
            f"Before the vault means before {cutoff.isoformat()} ({source})."
        )
        # order_by clears the model's ordering, which DISTINCT would select.
        org_ids = (
            versions.order_by("organization_id")
            .values_list("organization_id", flat=True)
            .distinct()
        )
        if options["check"]:
            return self._check(versions, org_ids, cutoff)
        if not options["apply"]:
            return self._dry_run(org_ids, cutoff)
        failed = []
        self.unconfirmed: list[str] = []
        for org_id in org_ids:
            try:
                self._migrate(Organization.objects.get(pk=org_id), cutoff)
            except (vault.MCPCredentialError, DataError) as e:
                failed.append(str(org_id))
                self.stderr.write(f"org {org_id}: not migrated: {self._text(e)}")
        if self.unconfirmed:
            self.stderr.write(
                f"{len(self.unconfirmed)} org(s) saved, but not confirmed by the "
                f"gateway: {', '.join(self.unconfirmed)}"
            )
        if failed:
            raise CommandError(
                f"{len(failed)} org(s) not migrated: {', '.join(failed)}"
            )

    def _text(self, error):
        """What to print for ``error``: its message can name a server."""
        if self.one_org:
            return str(error)
        return f"{type(error).__name__}, run with --org for the full text"

    def _remove_kept(self, org, apply):
        """Count, or with ``apply`` delete, the kept values: revoked
        shared credentials that are never sent, labelled ``KEPT_LABEL``."""
        rows = _kept_values()
        if org:
            rows = rows.filter(organization_id=org)
        counts = {}  # type: ignore[var-annotated]
        for org_id in rows.order_by("organization_id").values_list(
            "organization_id", flat=True
        ):
            counts[org_id] = counts.get(org_id, 0) + 1
        if not counts:
            self.stdout.write("No values kept by an earlier migration.")
            return
        if not apply:
            for org_id, n in counts.items():
                self.stdout.write(
                    f"org {org_id}: {n} value(s) kept by an earlier migration as revoked "
                    "credentials (never sent)"
                )
            self.stdout.write(
                "Dry run: nothing is deleted. Run with --remove-kept --apply to "
                "delete them."
            )
            return
        total = 0
        for org_id in counts:
            with transaction.atomic():
                lock_org(org_id)
                kept = _kept_values().filter(organization_id=org_id)
                deleted = kept.count()
                kept.delete()
            total += deleted
            self.stdout.write(
                f"org {org_id}: deleted {deleted} value(s) kept by an earlier migration"
            )
        self.stdout.write(f"Deleted {total} kept value(s) in {len(counts)} org(s).")

    def _check(self, versions, org_ids, cutoff):
        """Read only: the plaintext secrets of every version, and every org
        whose access default --apply would still set."""
        found = 0
        for row in versions.only("id", "organization_id", "version", "mcp"):
            paths = sorted(vault.config_secrets(row.mcp))
            if paths:
                found += len(paths)
                held = (
                    ", ".join(paths)
                    if self.one_org
                    else f"{len(paths)} plaintext MCP secret(s)"
                )
                self.stdout.write(f"org {row.organization_id} v{row.version}: {held}")
        pending = 0
        for org_id in org_ids:
            rows, active = _versions_of(org_id)
            if _opens_access(rows, active, cutoff) and _needs_access_default(
                active.mcp
            ):
                pending += 1
                self.stdout.write(
                    f"org {org_id} v{active.version}: mcp.access.default is not "
                    "set (MCP servers before the vault); --apply sets it to allow"
                )
        problems = []
        if found:
            problems.append(f"{found} plaintext MCP secret(s) remain in org configs")
        if pending:
            problems.append(f"{pending} org(s) still need mcp.access.default")
        if problems:
            raise CommandError("; ".join(problems) + " (run with --apply)")
        self.stdout.write(
            "No plaintext MCP secrets in org configs. Nothing is left to migrate."
        )

    def _dry_run(self, org_ids, cutoff):
        """What --apply would do, per org: read only, no lock taken."""
        self.stdout.write("Dry run: nothing is written. Run with --apply to migrate.")
        pending = opened = stated = gone = later = 0
        unchecked = []
        for org_id in org_ids:
            rows, active = _versions_of(org_id)
            plan = _Plan(
                Organization(pk=org_id),
                _opens_access(rows, active, cutoff),
                active.mcp if active is not None else {},
            )
            try:
                for row in rows:
                    plan.collect(row.mcp, active=row is active)
            except vault.MCPCredentialError as e:
                unchecked.append(str(org_id))
                self.stderr.write(f"org {org_id}: cannot be checked: {self._text(e)}")
                continue
            if plan.opens_access and _needs_access_default(active.mcp):
                opened += 1
            elif plan.opens_access:
                stated += 1
            elif _servers_before(rows, cutoff):
                gone += 1
                servers = len(_servers(active.mcp)) if active is not None else 0
                self.stdout.write(
                    f"org {org_id}: {servers} MCP server(s) now, --apply does not "
                    "set mcp.access.default: none of them matches a server from "
                    "before the vault"
                )
            elif active is not None and _servers(active.mcp):
                later += 1
            if not plan.needed(rows, active):
                continue
            pending += 1
            preview = plan.preview()
            in_place = sum(1 for row in rows if vault.config_secrets(row.mcp))
            access = (
                active is not None
                and plan.with_access_default(active.mcp) != active.mcp
            )
            # --apply writes the active version again when its mcp changes:
            # it holds a secret, or it gets the access default.
            new_active = active is not None and (
                bool(vault.config_secrets(active.mcp)) or access
            )
            self.stdout.write(
                f"org {org_id}: would store {preview.active + preview.revoked} "
                f"credential(s) ({preview.active} active, {preview.revoked} revoked), "
                f"keep {preview.kept} the active config already sends, revoke "
                f"{preview.unreferenced} unreferenced credential(s), rewrite "
                f"{in_place} version(s) in place, remove "
                f"{plan.dropped + preview.kept} superseded or unused secret(s)"
                + (
                    ", write the active config again as a new version"
                    if new_active
                    else ""
                )
                + (", set mcp.access.default=allow" if access else "")
                + _refused_text(plan, "would be stored")
            )
        self.stdout.write(
            f"Orgs that had MCP servers before the vault: {opened + stated + gone} "
            f"({opened} would get mcp.access.default=allow, {stated} already state "
            f"a default, {gone} have no server that matches one of those and are "
            f"not opened). Orgs with MCP servers only since then: {later} (not "
            "opened)."
        )
        if pending:
            self.stdout.write(
                f"{pending} org(s) to migrate: run with --apply to write it."
            )
        elif not unchecked:
            self.stdout.write("Nothing to migrate.")
        if unchecked:
            raise CommandError(
                f"{len(unchecked)} org(s) cannot be checked, and are in none of the "
                f"counts above: {', '.join(unchecked)}"
            )

    def _migrate(self, org, cutoff):
        with transaction.atomic():
            lock_org(org.pk)
            # The console saves that do not take the lock above take this one.
            lock_org_payload(org.pk)
            rows = list(
                AgentccOrgConfig._base_manager.select_for_update()
                .filter(organization=org)
                .order_by("-is_active", "deleted", "-version")
            )
            active = next((r for r in rows if r.is_active and not r.deleted), None)
            opens_access = _opens_access(rows, active, cutoff)
            plan = _Plan(org, opens_access, active.mcp if active is not None else {})
            for row in rows:
                plan.collect(row.mcp, active=row is active)
            if not plan.needed(rows, active):
                return
            plan.store_credentials()
            written = self._rewrite_active(org, active, plan)
            in_place = 0
            for row in rows:
                scrubbed = plan.scrub(row.mcp)
                if row is active and written is None:
                    scrubbed = plan.with_access_default(scrubbed)
                if scrubbed != row.mcp:
                    AgentccOrgConfig._base_manager.filter(pk=row.pk).update(
                        mcp=scrubbed
                    )
                    in_place += 1
        self.stdout.write(
            f"org {org.pk}: {len(plan.stored)} credential(s) stored, "
            f"{in_place} version(s) rewritten in place, "
            f"{plan.dropped} superseded or unused secret(s) removed"
            + (
                f", {len(plan.revoked)} unreferenced credential(s) revoked"
                if plan.revoked
                else ""
            )
            + (f", active config now v{written}" if written else "")
            + _refused_text(plan)
        )

    def _rewrite_active(self, org, active, plan):
        """Write the active version again through the writer (a new version,
        pushed) when its mcp section changes. Returns the new version's
        number, or None when nothing changes or the writer refuses it for
        another reason, in which case the caller rewrites it in place."""
        if (
            active is None
            or plan.with_access_default(plan.scrub(active.mcp)) == active.mcp
        ):
            return None

        def updater(config):
            config.mcp = plan.with_access_default(plan.scrub(config.mcp))

        try:
            # The command writes the vault's references (M14's write guard).
            with vault.vault_write():
                config, warnings = write_config_version_with(
                    org, updater, description=DESCRIPTION
                )
        except OrgConfigRejected as e:
            # No hint to run again with --org: that run has nothing left to refuse.
            kind = ", ".join(filter(None, (type(e).__name__, getattr(e, "code", None))))
            self.stderr.write(
                f"org {org.pk}: the writer refused a new version "
                f"({str(e) if self.one_org else kind}); "
                f"v{active.version} is rewritten in place"
            )
            return None
        if any(warning["code"] == GATEWAY_SYNC_FAILED for warning in warnings):
            self.unconfirmed.append(str(org.pk))
            self.stderr.write(
                f"org {org.pk}: v{config.version} is saved, but the gateway did not "
                "confirm it; the log line org_config_push_failed says more"
            )
        return config.version


class _Plan:
    """One org's secrets, by server key (a server id, or the fagi.<id> of a
    managed_tools.credentials entry), and the credentials that replace them."""

    def __init__(self, org, opens_access, active_mcp):
        self.org = org
        # The active version's mcp section as the command found it: a vault
        # credential wins over a plaintext secret only when this pushes it.
        self.active_mcp = active_mcp
        # Keys whose kept secret is the active version's own: the only ones
        # stored as active credentials.
        self.live = set()
        self.opens_access = opens_access
        self.secrets = {}  # key -> Secret: the active version's, else the newest
        # key -> the origin of its server's URL where that secret was held ("" for
        # a fagi.* key): the stored credential is bound to it.
        self.origins = {}
        self.credentials = {}  # key -> AgentccMCPCredential
        self.stored = []
        self.revoked = []  # ids of active credentials no config pushed
        # Keys whose secret in the active version the gateway would refuse.
        self.refused = set()
        self.kept_long_ids = set()
        self.dropped = 0

    def collect(self, mcp, *, active=False):
        """Rows arrive active first, then newest first, so the first usable
        secret seen for a key is the one the vault keeps."""
        for key, secret in _secrets_of(mcp):
            if secret is None:
                self.dropped += 1
            elif key not in self.secrets:
                self.secrets[key] = secret
                if len(key) > MAX_VAULT_SERVER_ID_LENGTH:
                    self.origins[key] = ""
                    self.kept_long_ids.add(key)
                    continue
                self.origins[key] = vault.origin_of(vault.configured_url(mcp, key))
                if not active:
                    continue
                if self._kept(key) or not vault.unplaceable(mcp, key, secret):
                    self.live.add(key)
                elif _inline_auth(mcp, key):
                    raise vault.MCPCredentialError(
                        f"{key}: its auth reaches the server today, and the gateway "
                        "would refuse it as a credential"
                    )
                else:
                    self.refused.add(key)
            elif secret != self.secrets[key]:
                self.dropped += 1

    def _kept(self, key):
        """Whether the active config already sends the vault's credential for
        ``key``, which then wins over a plaintext secret."""
        existing = vault.active_shared(self.org.pk, key)
        return existing is not None and vault.pushes_credential(
            self.active_mcp, existing
        )

    def needed(self, rows, active):
        if any(vault.config_secrets(row.mcp) for row in rows):
            return True
        return active is not None and self.with_access_default(active.mcp) != active.mcp

    def preview(self):
        """What store_credentials would do, read only (the dry run)."""
        kept = active = revoked = unreferenced = 0
        for key in self.secrets:
            if key in self.kept_long_ids:
                revoked += 1
                continue
            existing = vault.active_shared(self.org.pk, key)
            if existing is not None and vault.pushes_credential(
                self.active_mcp, existing
            ):
                kept += 1
                continue
            if existing is not None:
                unreferenced += AgentccMCPCredential.objects.filter(
                    organization_id=self.org.pk,
                    server_id=key,
                    scope=vault.Scope.SHARED,
                    status=Status.ACTIVE,
                ).count()
            if key in self.live:
                active += 1
            else:
                revoked += 1
        return _Preview(kept, active, revoked, unreferenced)

    def store_credentials(self):
        for key, secret in self.secrets.items():
            if key in self.kept_long_ids:
                credential = vault.store(
                    self.org,
                    _kept_server_id(key),
                    secret,
                    actor=None,
                    label=f"{KEPT_LABEL}: {key}"[:255],
                    status=Status.REVOKED,
                    origin="",
                )
                self.stored.append(credential)
                continue
            existing = vault.active_shared(self.org.pk, key)
            if existing is not None and vault.pushes_credential(
                self.active_mcp, existing
            ):
                # The active config already sends the vault's credential for
                # this server: it wins. One it references but does not send
                # (its server is not at the origin it is bound to, or it is
                # bound to none) is revoked below like one it does
                # not reference.
                self.credentials[key] = existing
                self.dropped += 1
                continue
            if existing is not None:
                # Active but sent by no config (a save disconnected it): it is
                # revoked, as create() does, and never bound to an entry.
                self.revoked.extend(
                    vault.revoke_server_credentials(
                        self.org, key, scope=vault.Scope.SHARED
                    )
                )
            credential = vault.store(
                self.org,
                key,
                secret,
                actor=None,
                label=LABEL,
                status=Status.ACTIVE if key in self.live else Status.REVOKED,
                origin=self.origins[key],
            )
            self.credentials[key] = credential
            self.stored.append(credential)

    def scrub(self, mcp):
        """``mcp`` with every secret removed and each server's or managed
        entry's credential reference in its place; returned unchanged when it
        holds no secret. Whether an entry's secret was usable is read from
        its clear value (a copy: the secrets are removed either way)."""
        if not vault.config_secrets(mcp):
            return mcp
        mcp = clear_mcp_secrets(mcp)
        for key, entry in _managed_entries(mcp):
            usable = vault.legacy_secret({"credential": entry}) is not None
            entry.pop("secret", None)
            if usable and key in self.credentials:
                entry.update(self._reference(key, entry.get("mode") or "shared"))
        for server_id, entry in _servers(mcp).items():
            if not isinstance(entry, dict):
                continue
            usable = vault.legacy_secret(entry) is not None
            entry.pop("auth", None)
            held = entry.get("credential")
            held = held if isinstance(held, dict) else {}
            held.pop("secret", None)
            if usable and server_id in self.credentials:
                held.update(self._reference(server_id, "shared"))
            if held:
                entry["credential"] = held
            else:
                entry.pop("credential", None)
        return mcp

    def with_access_default(self, mcp):
        """``mcp`` with ``access.default: allow`` for an org that had servers
        before the vault (M10's compatibility rule)."""
        if not (self.opens_access and _needs_access_default(mcp)):
            return mcp
        access = mcp.get("access")
        access = access if isinstance(access, dict) else {}
        return {**mcp, "access": {**access, "default": "allow"}}

    def _reference(self, key, mode):
        credential = self.credentials[key]
        return {
            "mode": mode,
            "credential_id": str(credential.pk),
            "state": credential.status,
        }


def _refused_text(plan, stored="stored"):
    if not plan.refused:
        return ""
    return (
        f"; {len(plan.refused)} of the active config's secret(s) {stored} revoked, "
        "because the gateway would refuse them there: remove and add again "
        f"{', '.join(sorted(plan.refused))}"
    )


def _inline_auth(mcp, key):
    """Whether the secret of ``key`` is its server's ``auth``, which the
    gateway sends today, and not a ``credential.secret``, which it does not."""
    entry = _servers(mcp).get(key)
    credential = entry.get("credential") if isinstance(entry, dict) else None
    held = credential.get("secret") if isinstance(credential, dict) else None
    return isinstance(entry, dict) and not isinstance(held, dict)


class _Preview(NamedTuple):
    """The credential writes --apply would make for one org."""

    kept: int  # vault credentials the active config already sends
    active: int  # credentials stored active
    revoked: int  # credentials stored revoked (only in older versions, or refused)
    unreferenced: int  # active credentials no config sends, revoked


def _kept_values():
    """The rows an earlier migration kept: revoked, shared, no user, no author, and
    labelled with its kept-value prefix. Nothing sends or references them."""
    return AgentccMCPCredential._base_manager.filter(
        status=Status.REVOKED,
        scope=vault.Scope.SHARED,
        user__isnull=True,
        created_by__isnull=True,
        label__startswith=KEPT_LABEL + ":",
    )


def _versions_of(org_id):
    """An org's config versions, active first, then newest first, and its
    active version (or None). Read only: no lock."""
    rows = list(
        AgentccOrgConfig._base_manager.filter(organization_id=org_id).order_by(
            "-is_active", "deleted", "-version"
        )
    )
    return rows, next((r for r in rows if r.is_active and not r.deleted), None)


def _addresses(mcp):
    """(server id, URL or None) for each MCP server of an mcp section."""
    return [
        (server_id, vault.configured_url(mcp, server_id)) for server_id in _servers(mcp)
    ]


def _servers_before(rows, cutoff):
    """``_addresses`` of the MCP servers the org had before ``cutoff`` (the vault),
    each once: most versions hold the same servers."""
    return {
        address
        for row in rows
        if row.created_at < cutoff
        for address in _addresses(row.mcp)
    }


def _opens_access(rows, active, cutoff):
    """Whether the active config still has an MCP server from before
    ``cutoff``: M10's compatibility rule then gives the org
    mcp.access.default=allow. The same URL is the same server, renamed or not;
    so is the same id with the same scheme, host and port. A URL that cannot be
    read matches none. Every server added since then came with the default deny,
    so there is no access to give back."""
    if active is None:
        return False
    before = _servers_before(rows, cutoff)
    return any(
        vault.same_upstream(url, old_url)
        or (
            server_id == old_id
            and vault.origin_of(url) != ""
            and vault.origin_of(url) == vault.origin_of(old_url)
        )
        for server_id, url in _addresses(active.mcp)
        for old_id, old_url in before
    )


def _cutoff(servers_before):
    """The date that counts as "before the vault", and where it comes from."""
    if servers_before:
        cutoff = parse_datetime(servers_before)
        if cutoff is None or cutoff.tzinfo is None:
            raise CommandError(
                "--servers-before must be an ISO datetime with a timezone"
            )
        return cutoff, "from --servers-before"
    for app_label, mig_name in VAULT_MIGRATIONS:
        applied = (
            MigrationRecorder.Migration.objects.filter(app=app_label, name=mig_name)
            .values_list("applied", flat=True)
            .first()
        )
        if applied is not None:
            return applied, f"when migration {app_label}.{mig_name} was applied"
    raise CommandError(f"migration {'.'.join(VAULT_MIGRATION)} is not applied")


def _secrets_of(mcp):
    """(key, Secret or None) for each secret an mcp section holds, read as
    the push sent it; None for one the gateway never sent. Whether an entry
    holds a secret is read from the stored section, its value from the clear
    copy (``clear_mcp_secrets``)."""
    clear = clear_mcp_secrets(mcp)
    clear_servers = _servers(clear)
    found = []
    for server_id, entry in _servers(mcp).items():
        if vault.config_secrets({"servers": {server_id: entry}}):
            found.append((server_id, vault.legacy_secret(clear_servers[server_id])))
    for (key, entry), (_, clear_entry) in zip(
        _managed_entries(mcp), _managed_entries(clear), strict=True
    ):
        if entry.get("secret") not in (None, {}):
            found.append((key, vault.legacy_secret({"credential": clear_entry})))
    return found


def _servers(mcp):
    servers = mcp.get("servers") if isinstance(mcp, dict) else None
    return servers if isinstance(servers, dict) else {}


def _managed_entries(mcp):
    """(key, entry) for each managed_tools.credentials entry, under every
    spelling of managed_tools."""
    entries = []
    for section in vault.managed_tools_sections(mcp):
        credentials = section.get("credentials")
        for key, entry in (
            credentials if isinstance(credentials, dict) else {}
        ).items():
            if isinstance(entry, dict):
                entries.append((key, entry))
    return entries


def _needs_access_default(mcp):
    access = mcp.get("access") if isinstance(mcp, dict) else None
    return bool(_servers(mcp)) and not (
        isinstance(access, dict) and "default" in access
    )
