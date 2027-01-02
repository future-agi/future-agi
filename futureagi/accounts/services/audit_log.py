"""Access to the organization's recorded audit events."""

from accounts.models.organization import Organization
from tfc.ee_gating import EEFeature, check_ee_feature


def check_audit_log_entitlement(organization: Organization) -> None:
    """Call after checking the reader's role. Recording events needs no license."""
    check_ee_feature(EEFeature.AUDIT_LOGS, org_id=str(organization.pk))
