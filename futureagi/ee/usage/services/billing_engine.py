"""Compatibility alias & scoped-credit billing helpers for the billing engine.

When ``ee.cloud.billing.billing_engine`` is installed (cloud deployments),
this module forwards to it while ensuring the scoped-credit product/invoice
deduction helpers from ``ee.usage.services.rating`` are always available.
In self-hosted / OSS builds without ``ee.cloud``, the scoped-credit rating
helpers remain directly importable from this module.
"""

from __future__ import annotations

import sys

from ee.usage.services.rating import (
    apply_scoped_credits_to_invoice_lines,
    apply_scoped_credits_to_product_charge,
    product_to_credit_category,
)

try:
    from ee.cloud.billing import billing_engine as _billing_engine
except ModuleNotFoundError:
    _billing_engine = None

if _billing_engine is not None:
    if not hasattr(_billing_engine, "product_to_credit_category"):
        _billing_engine.product_to_credit_category = product_to_credit_category
    if not hasattr(_billing_engine, "apply_scoped_credits_to_product_charge"):
        _billing_engine.apply_scoped_credits_to_product_charge = (
            apply_scoped_credits_to_product_charge
        )
    if not hasattr(_billing_engine, "apply_scoped_credits_to_invoice_lines"):
        _billing_engine.apply_scoped_credits_to_invoice_lines = (
            apply_scoped_credits_to_invoice_lines
        )
    sys.modules[__name__] = _billing_engine

__all__ = [
    "product_to_credit_category",
    "apply_scoped_credits_to_product_charge",
    "apply_scoped_credits_to_invoice_lines",
]
