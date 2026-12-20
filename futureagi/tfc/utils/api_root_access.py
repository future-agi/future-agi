"""Require authentication on DRF ``DefaultRouter`` API root views.

``REST_FRAMEWORK`` leaves ``DEFAULT_PERMISSION_CLASSES`` unset so views declare
their own permissions explicitly. DRF's ``APIRootView`` inherits that default,
which leaves every ``DefaultRouter`` app root open to anonymous requests unless
configured explicitly.

``install_api_root_access`` sets ``APIRootView.permission_classes`` to
``(IsAuthenticated,)`` so every mounted ``DefaultRouter`` root view requires an
authenticated caller while leaving ``APIView.permission_classes`` and each
registered endpoint's own authentication and permissions unchanged.
"""

from __future__ import annotations

from rest_framework.permissions import IsAuthenticated
from rest_framework.routers import APIRootView


def install_api_root_access() -> None:
    """Require authentication on DRF ``DefaultRouter`` API root views.

    Idempotent and safe to call from both ``TfcConfig.ready()`` and
    ``tfc.urls``.
    """
    APIRootView.permission_classes = (IsAuthenticated,)
