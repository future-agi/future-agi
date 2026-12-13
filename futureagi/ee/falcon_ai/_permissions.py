"""Enterprise license gate mixin for Falcon AI / Chat & Connectors views.

Matches the canonical Error Feed / Instant Eval / Insights license mixin
pattern (``tracer.views.feed._permissions.ErrorFeedLicenseRequired``):
runs in ``APIView.initial`` after authentication and before any handler,
raising HTTP 402 ``FeatureUnavailable`` / ``CapabilityDenied`` whenever the
deployment or plan lacks ``falcon_ai``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from tfc.ee_gating import EEFeature

if TYPE_CHECKING:
    from rest_framework.views import APIView as _MixinBase
else:
    _MixinBase = object


class FalconAILicenseRequired(_MixinBase):
    """Mixin denying Falcon AI / Chat & Connector APIs without ``falcon_ai``."""

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        from tfc.ee_gating import check_ee_feature

        org = getattr(request, "organization", None) or getattr(
            request.user, "organization", None
        )
        check_ee_feature(EEFeature.FALCON_AI, org_id=str(org.id) if org else None)
