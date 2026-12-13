"""Fallback dispatch claim helper until agentcc.services.dispatch_claims lands."""  # noqa: FORMAT

# noqa: I001
from __future__ import annotations


def claim_dispatch_once(claim_key: str, *, ttl_seconds: int = 3600, **kwargs) -> bool:
    try:
        from agentcc.services.dispatch_claims import claim_dispatch_once as _claim

        return _claim(claim_key, ttl_seconds=ttl_seconds, **kwargs)
    except ImportError:
        from django.core.cache import cache

        return bool(cache.add(f"dispatch_claim:{claim_key}", "1", timeout=ttl_seconds))
