"""Named credential sets that production certification cases launch with.

A suite manifest names one or more sets (``agent.credentials``); each set maps
runtime aliases the agent reads to platform-vault secrets in the certification
organization. Values are stored only in ``HostedHarnessSecret``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from django.db import transaction

from simulate.credential_validation import (
    check_credential_values,
    validate_google_service_account,
)
from simulate.models import CertificationCredentialSet, HostedHarnessSecret
from simulate.services.harness_credentials import mint_secret_refs, staged_file_key
from simulate.services.hosted_harness import HostedHarnessError

# The one file-shaped credential: Platform delivers it as JSON under this alias,
# and ALK writes it to a private file named by GOOGLE_APPLICATION_CREDENTIALS.
GOOGLE_ADC_ALIAS = "GOOGLE_APPLICATION_CREDENTIALS_JSON"
# check_credential_values permits lowercase; certification sets require UPPER_SNAKE_CASE.
_ALIAS_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")


def store_credential_set(
    organization: Any,
    name: str,
    values: Mapping[str, str],
) -> CertificationCredentialSet:
    """Store each value in the vault and point the named set at them.

    Storing a set again replaces its references.
    """
    # shortcut: values a replaced set pointed at stay in the vault; delete them if
    # rotation volume ever matters.
    if not values:
        raise ValueError("a credential set needs at least one value")
    problems = check_credential_values(values)
    if problems:
        raise ValueError("; ".join(problems))
    for alias, value in values.items():
        if not _ALIAS_RE.match(alias):
            raise ValueError(f"{alias!r} is not an environment variable name")
        if not value:
            raise ValueError(f"{alias} is empty")
    adc_compact: str | None = None
    if GOOGLE_ADC_ALIAS in values:
        raw_adc = values[GOOGLE_ADC_ALIAS]
        try:
            adc = json.loads(raw_adc)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{GOOGLE_ADC_ALIAS} is not valid JSON") from exc
        detail = validate_google_service_account(adc)
        if detail is not None:
            raise ValueError(f"{GOOGLE_ADC_ALIAS}: {detail}")
        adc_compact = json.dumps(adc, separators=(",", ":"))

    with transaction.atomic():
        plain = {a: v for a, v in values.items() if a != GOOGLE_ADC_ALIAS}
        refs = {
            a: ref["key"] for a, ref in mint_secret_refs(organization, plain).items()
        }
        if adc_compact is not None:
            # The file prefix is what makes the resolver deliver it as a file.
            # Always org-scoped (workspace=None) so any campaign workspace resolves it.
            key = staged_file_key(None)
            HostedHarnessSecret.objects.create(
                organization=organization,
                name=key,
                version="1",
                encrypted_value=adc_compact,
            )
            refs[GOOGLE_ADC_ALIAS] = key
        credential_set, _ = (
            CertificationCredentialSet.no_workspace_objects.update_or_create(
                organization=organization, name=name, defaults={"refs": refs}
            )
        )
    return credential_set


def credential_set_secret_refs(
    organization: Any, name: str
) -> dict[str, dict[str, str]]:
    """The set's references, keyed by runtime alias, in the hosted job's
    ``agent.secret_refs`` shape. Refused when the set or one of its values is
    missing, so a case fails before anything launches."""
    credential_set = CertificationCredentialSet.no_workspace_objects.filter(
        organization=organization, name=name
    ).first()
    if credential_set is None:
        raise HostedHarnessError(
            "credential_set_missing",
            f"certification credential set {name!r} does not exist in this organization",
            status_code=422,
        )
    refs = {}
    for alias, key in sorted(credential_set.refs.items()):
        secret = (
            HostedHarnessSecret.no_workspace_objects.filter(
                organization=organization, name=key
            )
            .order_by("-created_at")
            .first()
        )
        if secret is None:
            raise HostedHarnessError(
                "credential_value_missing",
                f"certification credential set {name!r} has no stored value for {alias}",
                status_code=422,
                details={"name": alias},
            )
        refs[alias] = {
            "manager": "platform-vault",
            "key": key,
            "version": secret.version,
            "purpose": "target_provider",
        }
    return refs
