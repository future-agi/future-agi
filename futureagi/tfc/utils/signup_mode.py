"""Shared self-hosted OSS sign-up mode resolution."""

from __future__ import annotations

import os


def is_oss_public_signup_open() -> bool:
    """Return whether self-hosted OSS public sign-up is explicitly kept open.

    Honors ``SIGNUP_MODE`` (``open`` vs ``closed`` / ``invite_only``) first,
    then falls back to the legacy boolean ``OSS_ALLOW_PUBLIC_SIGNUP`` switch.
    Defaults to ``False`` (closed after the first owner is created).
    """
    signup_mode = os.getenv("SIGNUP_MODE", "").strip().lower()
    if signup_mode:
        return signup_mode == "open"
    return os.getenv("OSS_ALLOW_PUBLIC_SIGNUP", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
