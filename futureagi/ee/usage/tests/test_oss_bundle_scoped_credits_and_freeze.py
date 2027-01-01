"""Unit & red-team security tests for OSS / All-Models Scoped Credits and Promo Kill-Switch.

Covers:
1. Credit scopes (`ee/usage/models/custom_billing.py`):
   - `oss_bundle` and `all_models_bundle` registered in `CREDIT_SCOPE_CHOICES`,
     `VALID_CREDIT_SCOPES`, and `BUNDLE_CREDIT_SCOPES`.
   - Strict scope isolation in `ScopedCreditGrant.applies_to()`:
     - `oss_bundle` NEVER applies to `all_models_bundle`, `observe`, or `evaluate`.
     - `all_models_bundle` NEVER applies to `oss_bundle` directly.
     - Generic platform `"all"` grants NEVER bleed into `oss_bundle` or `all_models_bundle`.
2. Zero-debt invariant, deterministic draw order, & configured expiry sweep
   (`ee/usage/services/scoped_credits.py`):
   - Strict zero-debt invariant: consuming more than available clamps balance at
     `Decimal("0.000000")`, NEVER creates negative debt, NEVER touches general
     `funding.Bucket.PROMO` or `ManagedCreditAccount`.
   - Deterministic draw order:
     - OSS models draw `oss_bundle` FIRST (preserving Frontier pool on multi-pool tiers),
       only falling over to `all_models_bundle` after `oss_bundle` is exhausted.
     - Frontier models draw `all_models_bundle` ONLY — NEVER drawing `oss_bundle`!
     - Excluded models (video/image/realtime_audio/deep_research) draw zero from bundles.
   - `billing_mode="bundle_only"` hard-stops on remainder without touching wallet.
   - Idempotent replay on `idempotency_key` never double-deducts.
   - Idempotent expiry sweep (`expire_bundle_scoped_credits`) zeroes
     remaining balance, deactivates expired bundle grants, leaves active/non-bundle
     grants untouched, writes zero duplicate entries on re-run, and NEVER auto-charges.
   - Strictly config-driven `BUNDLE_PROMO_EXPIRE_AT` (unset by default).
   - Instant revocation (`revoke_org_bundle_grants`) on Stripe dispute zeroes &
     deactivates all active org bundle grants while leaving platform grants intact.
3. Instant Kill-Switch (`ee/usage/services/money_freeze.py`):
   - `FREEZE_OSS_BUNDLE_PROMO` env var & Django setting detection.
   - Instant Redis flag sync (`bundle:freeze:promo` read by `agentcc-gateway`) via
     `set_oss_bundle_promo_freeze` and `sync_oss_bundle_promo_freeze_to_redis`
     tested against an in-memory Redis test double.
   - Active kill-switch blocks promo consumption in `consume_bundle_scoped_credits`
     while paid non-promo bundle grants remain usable.
   - Existing `funding.py` (`Bucket.PROMO`, `WALLET_ORDER`) remains completely untouched.
"""

from __future__ import annotations

import sys
import types
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import django
import pytest
from django.conf import settings as django_settings
from django.core.exceptions import ValidationError

REPO_FUTUREAGI = Path(__file__).resolve().parents[3]
if str(REPO_FUTUREAGI) not in sys.path:
    sys.path.insert(0, str(REPO_FUTUREAGI))

_STANDALONE = not django_settings.configured
if _STANDALONE:
    # Pre-register lightweight package stubs BEFORE django.setup() so ee.usage
    # registers as an installed app without pulling in all 30+ backend apps.
    def _ensure_pkg(name: str, path: list[str] | None = None) -> types.ModuleType:
        if name in sys.modules:
            return sys.modules[name]
        mod = types.ModuleType(name)
        mod.__path__ = list(path or [])
        sys.modules[name] = mod
        if "." in name:
            parent, child = name.rsplit(".", 1)
            setattr(_ensure_pkg(parent), child, mod)
        return mod

    for pkg in ("accounts", "accounts.models"):
        _ensure_pkg(pkg)
    _ensure_pkg("tfc", [str(REPO_FUTUREAGI / "tfc")])
    _ensure_pkg("tfc.utils", [str(REPO_FUTUREAGI / "tfc" / "utils")])

    from importlib.machinery import ModuleSpec

    usage_models_pkg = _ensure_pkg(
        "ee.usage.models", [str(REPO_FUTUREAGI / "ee" / "usage" / "models")]
    )
    usage_models_pkg.__spec__ = ModuleSpec("ee.usage.models", None, is_package=True)

    from django.apps import AppConfig

    class _StandaloneUsageAppConfig(AppConfig):
        name = "ee.usage"
        label = "usage"
        path = str(REPO_FUTUREAGI / "ee" / "usage")

        def import_models(self):
            self.models = {}

    usage_apps_mod = types.ModuleType("ee.usage.apps")
    usage_apps_mod.UsageConfig = _StandaloneUsageAppConfig
    sys.modules["ee.usage.apps"] = usage_apps_mod

    django_settings.configure(
        DEBUG=True,
        SECRET_KEY="test-only-futureagi-oss-bundle-scoped-credits",
        USE_TZ=True,
        TIME_ZONE="UTC",
        INSTALLED_APPS=[
            "django.contrib.contenttypes",
            "django.contrib.auth",
            "ee.usage.apps.UsageConfig",
        ],
        DATABASES={
            "default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}
        },
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

    from django.db import models as dj_models

    class _StubBaseModel(dj_models.Model):
        created_at = dj_models.DateTimeField(auto_now_add=True)
        updated_at = dj_models.DateTimeField(auto_now=True)
        deleted = dj_models.BooleanField(default=False)

        class Meta:
            abstract = True

    class _StubOrganization(dj_models.Model):
        name = dj_models.CharField(max_length=128, default="")

        class Meta:
            app_label = "auth"
            managed = False

    class _StubUser(dj_models.Model):
        email = dj_models.CharField(max_length=128, default="")

        class Meta:
            app_label = "auth"
            managed = False

    base_mod = types.ModuleType("tfc.utils.base_model")
    base_mod.BaseModel = _StubBaseModel
    sys.modules["tfc.utils.base_model"] = base_mod

    org_mod = types.ModuleType("accounts.models.organization")
    org_mod.Organization = _StubOrganization
    sys.modules["accounts.models.organization"] = org_mod

    user_mod = types.ModuleType("accounts.models.user")
    user_mod.User = _StubUser
    sys.modules["accounts.models.user"] = user_mod

    # Minimal stub for ManagedCreditAccount / ManagedCreditEntry used by money_freeze.
    mc_models_mod = types.ModuleType("ee.usage.models.managed_credits")

    class _StubKind:
        DISPUTE_HOLD = "dispute_hold"
        DISPUTE_RELEASE = "dispute_release"

    class _StubManagedCreditEntry:
        Kind = _StubKind
        objects = SimpleNamespace(
            filter=lambda **kw: SimpleNamespace(
                values=lambda *a: [],
                exclude=lambda **kw2: SimpleNamespace(exists=lambda: False),
            )
        )

    class _StubManagedCreditAccount:
        objects = SimpleNamespace(
            filter=lambda **kw: SimpleNamespace(
                values_list=lambda *a, **k: SimpleNamespace(first=lambda: 0)
            )
        )

    mc_models_mod.ManagedCreditAccount = _StubManagedCreditAccount
    mc_models_mod.ManagedCreditEntry = _StubManagedCreditEntry
    sys.modules["ee.usage.models.managed_credits"] = mc_models_mod
    _ = usage_models_pkg

from ee.usage.models.custom_billing import (  # noqa: E402
    BUNDLE_CREDIT_SCOPES,
    CREDIT_SCOPE_CHOICES,
    VALID_CREDIT_SCOPES,
    ScopedCreditEntryTypeChoices,
    ScopedCreditGrant,
    validate_eligible_categories,
)
from ee.usage.services import funding, money_freeze, scoped_credits  # noqa: E402


class _InMemoryFakeRedis:
    """Minimal in-memory Redis double matching redis-py bytes semantics."""

    def __init__(self) -> None:
        self._kv: dict[str, bytes] = {}
        self._hashes: dict[str, dict[str, bytes]] = {}
        self._ttls: dict[str, int] = {}

    @staticmethod
    def _encode(value: object) -> bytes:
        if isinstance(value, bytes):
            return value
        return str(value).encode("utf-8")

    def get(self, key: str) -> bytes | None:
        return self._kv.get(key)

    def set(self, key: str, value: object, ex: int | None = None) -> bool:
        self._kv[key] = self._encode(value)
        if ex is not None:
            self._ttls[key] = int(ex)
        return True

    def delete(self, key: str) -> int:
        existed = key in self._kv
        self._kv.pop(key, None)
        self._ttls.pop(key, None)
        return 1 if existed else 0

    def hget(self, key: str, field: str) -> bytes | None:
        bucket = self._hashes.get(key)
        if bucket is None:
            return None
        return bucket.get(field)

    def hset(self, key: str, field: str, value: object) -> int:
        bucket = self._hashes.setdefault(key, {})
        is_new = field not in bucket
        bucket[field] = self._encode(value)
        return 1 if is_new else 0

    def incrby(self, key: str, amount: int = 1) -> int:
        current = int(self._kv.get(key, b"0").decode("utf-8"))
        updated = current + int(amount)
        self._kv[key] = str(updated).encode("utf-8")
        return updated

    def decrby(self, key: str, amount: int = 1) -> int:
        return self.incrby(key, -int(amount))

    def expire(self, key: str, seconds: int) -> bool:
        if key not in self._kv and key not in self._hashes:
            return False
        self._ttls[key] = int(seconds)
        return True

    def eval(self, *_args, **_kwargs):
        raise RuntimeError("unknown command 'EVAL'")


# ── In-memory ORM harness for DB-free execution of real scoped_credits logic ─


class _InMemoryGrant:
    """Thin wrapper using REAL ScopedCreditGrant.applies_to / is_active_at methods."""

    _next_id = 1

    def __init__(
        self,
        *,
        organization,
        name: str,
        eligible_categories: list[str],
        monthly_amount_usd: Decimal,
        remaining_balance_usd: Decimal,
        expires_at: datetime | None = None,
        starts_at: datetime | None = None,
        active: bool = True,
        created_at: datetime | None = None,
    ):
        self.id = _InMemoryGrant._next_id
        self.pk = self.id
        _InMemoryGrant._next_id += 1
        self.organization = organization
        self.organization_id = organization.pk
        self.name = name
        self.eligible_categories = validate_eligible_categories(eligible_categories)
        self.monthly_amount_usd = Decimal(str(monthly_amount_usd))
        self.remaining_balance_usd = Decimal(str(remaining_balance_usd))
        self.expires_at = expires_at
        self.starts_at = starts_at
        self.active = active
        self.created_at = created_at or datetime(2030, 6, 1, tzinfo=UTC)
        self.updated_at = self.created_at

    def applies_to(self, category: str) -> bool:
        return ScopedCreditGrant.applies_to(self, category)

    def is_active_at(self, now=None) -> bool:
        return ScopedCreditGrant.is_active_at(self, now=now)

    def save(self, update_fields=None):
        if self.remaining_balance_usd < Decimal("0"):
            raise ValueError("negative balance prohibited")


class _InMemoryLedgerEntry:
    _next_id = 1

    def __init__(self, **kwargs):
        self.id = _InMemoryLedgerEntry._next_id
        self.pk = self.id
        _InMemoryLedgerEntry._next_id += 1
        for k, v in kwargs.items():
            setattr(self, k, v)
        self.grant_id = self.grant.id


class _FakeQuerySet:
    def __init__(self, rows: list):
        self._rows = list(rows)

    def select_for_update(self):
        return self

    def select_related(self, *_args):
        return self

    def filter(self, **kwargs):
        out = []
        for row in self._rows:
            match = True
            for key, val in kwargs.items():
                if key.endswith("__gt"):
                    field = key[:-4]
                    if not (getattr(row, field) > val):
                        match = False
                elif key.endswith("__lte"):
                    field = key[:-5]
                    v = getattr(row, field)
                    if v is None or not (v <= val):
                        match = False
                elif key.endswith("__isnull"):
                    field = key[:-8]
                    is_null = getattr(row, field) is None
                    if is_null != bool(val):
                        match = False
                elif key.endswith("__startswith"):
                    field = key[:-12]
                    if not str(getattr(row, field) or "").startswith(str(val)):
                        match = False
                elif key.endswith("__in"):
                    field = key[:-4]
                    if getattr(row, field) not in val:
                        match = False
                else:
                    if getattr(row, key) != val:
                        match = False
                if not match:
                    break
            if match:
                out.append(row)
        return _FakeQuerySet(out)

    def order_by(self, *fields):
        def _sort_key(row):
            parts = []
            for f in fields:
                if isinstance(f, str):
                    parts.append((0, getattr(row, f)))
                else:
                    # Handle F("expires_at").asc(nulls_last=True)
                    val = getattr(row, "expires_at", None)
                    parts.append(
                        (
                            1 if val is None else 0,
                            val or datetime.max.replace(tzinfo=UTC),
                        )
                    )
            return tuple(parts)

        return _FakeQuerySet(sorted(self._rows, key=_sort_key))

    def get(self, pk=None):
        for r in self._rows:
            if r.pk == pk:
                return r
        raise LookupError(f"Row pk={pk} not found")

    def first(self):
        return self._rows[0] if self._rows else None

    def exists(self) -> bool:
        return bool(self._rows)

    def __iter__(self):
        return iter(self._rows)


class _InMemoryStore:
    def __init__(self):
        self.grants: list[_InMemoryGrant] = []
        self.entries: list[_InMemoryLedgerEntry] = []

    def add_grant(self, **kwargs) -> _InMemoryGrant:
        g = _InMemoryGrant(**kwargs)
        self.grants.append(g)
        return g

    def grant_manager(self):
        store = self

        class _Mgr:
            def select_for_update(self):
                return _FakeQuerySet(store.grants)

            def filter(self, **kwargs):
                return _FakeQuerySet(store.grants).filter(**kwargs)

        return _Mgr()

    def entry_manager(self):
        store = self

        class _Mgr:
            def select_related(self, *args):
                return _FakeQuerySet(store.entries)

            def filter(self, **kwargs):
                return _FakeQuerySet(store.entries).filter(**kwargs)

            def create(self, **kwargs):
                idem = kwargs["idempotency_key"]
                if any(e.idempotency_key == idem for e in store.entries):
                    raise ValueError(f"Duplicate idempotency_key {idem}")
                entry = _InMemoryLedgerEntry(**kwargs)
                store.entries.append(entry)
                return entry

        return _Mgr()


@pytest.fixture
def scoped_store(monkeypatch):
    """Patch ScopedCreditGrant/ScopedCreditLedgerEntry managers & atomic() for fast unit execution."""
    store = _InMemoryStore()
    monkeypatch.setattr(scoped_credits.transaction, "atomic", lambda: nullcontext())
    monkeypatch.setattr(
        scoped_credits,
        "ScopedCreditGrant",
        SimpleNamespace(objects=store.grant_manager()),
    )
    monkeypatch.setattr(
        scoped_credits,
        "ScopedCreditLedgerEntry",
        SimpleNamespace(objects=store.entry_manager()),
    )
    # Stub Organization.objects.select_for_update().filter(...).first()
    import accounts.models.organization as org_mod

    monkeypatch.setattr(
        org_mod,
        "Organization",
        SimpleNamespace(
            objects=SimpleNamespace(
                select_for_update=lambda *_a, **_kw: SimpleNamespace(
                    filter=lambda **kw: SimpleNamespace(first=lambda: None)
                )
            )
        ),
    )
    return store


# ── 1. Scopes & Strict Cross-Bucket Isolation ───────────────────────────────


class TestBundleCreditScopesAndIsolation:
    def test_oss_bundle_and_all_models_bundle_scopes_registered(self):
        keys = {k for k, _ in CREDIT_SCOPE_CHOICES}
        assert "oss_bundle" in keys
        assert "all_models_bundle" in keys
        assert "oss_bundle" in VALID_CREDIT_SCOPES
        assert "all_models_bundle" in VALID_CREDIT_SCOPES
        assert BUNDLE_CREDIT_SCOPES == frozenset({"oss_bundle", "all_models_bundle"})
        assert validate_eligible_categories(["oss_bundle"]) == ["oss_bundle"]
        assert validate_eligible_categories(["all_models_bundle"]) == [
            "all_models_bundle"
        ]
        with pytest.raises(ValidationError):
            validate_eligible_categories(["invalid_bundle_scope"])

    def test_strict_scope_isolation_no_bleed_from_all_or_cross_bundle(self):
        org = SimpleNamespace(pk="org-iso-1")
        g_oss = _InMemoryGrant(
            organization=org,
            name="OSS Tier B Pool",
            eligible_categories=["oss_bundle"],
            monthly_amount_usd=Decimal("100.00"),
            remaining_balance_usd=Decimal("100.00"),
        )
        g_frontier = _InMemoryGrant(
            organization=org,
            name="All-Models Frontier Pool",
            eligible_categories=["all_models_bundle"],
            monthly_amount_usd=Decimal("80.00"),
            remaining_balance_usd=Decimal("80.00"),
        )
        g_platform_all = _InMemoryGrant(
            organization=org,
            name="Enterprise All Platform",
            eligible_categories=["all"],
            monthly_amount_usd=Decimal("1000.00"),
            remaining_balance_usd=Decimal("1000.00"),
        )

        # oss_bundle ONLY matches oss_bundle
        assert g_oss.applies_to("oss_bundle") is True
        assert g_oss.applies_to("all_models_bundle") is False
        assert g_oss.applies_to("observe") is False
        assert g_oss.applies_to("evaluate") is False

        # all_models_bundle ONLY matches all_models_bundle
        assert g_frontier.applies_to("all_models_bundle") is True
        assert g_frontier.applies_to("oss_bundle") is False
        assert g_frontier.applies_to("observe") is False

        # Generic platform "all" grant applies to platform scopes, NEVER bundle scopes!
        assert g_platform_all.applies_to("observe") is True
        assert g_platform_all.applies_to("evaluate") is True
        assert g_platform_all.applies_to("oss_bundle") is False
        assert g_platform_all.applies_to("all_models_bundle") is False

    def test_general_funding_promo_bucket_completely_untouched(self):
        # Verify funding.py invariants remain intact and bundle scopes are NOT in funding.Bucket
        assert funding.WALLET_ORDER == (
            funding.Bucket.PROMO,
            funding.Bucket.COMMIT,
            funding.Bucket.PURCHASED,
        )
        assert {b.value for b in funding.Bucket} == {
            "promo",
            "commit",
            "purchased",
            "debt",
        }


# ── 2. Deterministic Draw Order, Zero-Debt Invariant, & Expiry Sweep ───────


class TestBundleDrawOrderZeroDebtAndExpirySweep:
    def test_deterministic_draw_order_oss_first_on_oss_and_frontier_only_on_frontier(
        self, scoped_store
    ):
        org = SimpleNamespace(pk="org-multi-pool")
        now = datetime(2028, 6, 5, 12, 0, 0, tzinfo=UTC)
        fake_redis = _InMemoryFakeRedis()

        # Multi-pool org holds BOTH oss_bundle and all_models_bundle (80 USD Frontier)
        g_oss = scoped_store.add_grant(
            organization=org,
            name="OSS Bundle Pool",
            eligible_categories=["oss_bundle"],
            monthly_amount_usd=Decimal("50.00"),
            remaining_balance_usd=Decimal("50.00"),
            expires_at=datetime(2028, 7, 1, tzinfo=UTC),
        )
        g_frontier = scoped_store.add_grant(
            organization=org,
            name="Frontier Pool",
            eligible_categories=["all_models_bundle"],
            monthly_amount_usd=Decimal("80.00"),
            remaining_balance_usd=Decimal("80.00"),
            expires_at=datetime(2028, 7, 1, tzinfo=UTC),
        )
        # Also has a Startup/Platform "all" grant that MUST NEVER be touched by model calls
        g_platform = scoped_store.add_grant(
            organization=org,
            name="Platform Credits",
            eligible_categories=["all"],
            monthly_amount_usd=Decimal("500.00"),
            remaining_balance_usd=Decimal("500.00"),
        )

        # 1) OSS model call draws oss_bundle FIRST — Frontier pool untouched!
        r_oss = scoped_credits.consume_bundle_scoped_credits(
            org,
            model_class="oss_flagship",
            amount_usd=Decimal("30.00"),
            idempotency_key="req-oss-1",
            now=now,
            redis_client=fake_redis,
        )
        assert r_oss["applied_usd"] == Decimal("30.00")
        assert r_oss["remainder_to_bill_usd"] == Decimal("0.00")
        assert r_oss["scopes_used"] == ["oss_bundle"]
        assert g_oss.remaining_balance_usd == Decimal("20.000000")
        assert g_frontier.remaining_balance_usd == Decimal("80.00")
        assert g_platform.remaining_balance_usd == Decimal("500.00")

        # 2) Frontier model call draws ONLY all_models_bundle — NEVER oss_bundle!
        r_front = scoped_credits.consume_bundle_scoped_credits(
            org,
            model_class="frontier_bundle",
            amount_usd=Decimal("90.00"),  # exceeds 80 USD Frontier pool!
            idempotency_key="req-front-1",
            now=now,
            billing_mode="bundle_only",
            redis_client=fake_redis,
        )
        assert r_front["applied_usd"] == Decimal("80.00")
        assert r_front["remainder_to_bill_usd"] == Decimal("10.00")
        assert r_front["scopes_used"] == ["all_models_bundle"]
        assert r_front["hard_stopped"] is True
        # Strict zero-debt invariant: Frontier clamped at 0, oss_bundle untouched (20 USD), platform untouched!
        assert g_frontier.remaining_balance_usd == Decimal("0.000000")
        assert g_oss.remaining_balance_usd == Decimal("20.000000")
        assert g_platform.remaining_balance_usd == Decimal("500.00")

        # 3) Excluded model (video / deep_research) receives ZERO bundle credit
        r_excl = scoped_credits.consume_bundle_scoped_credits(
            org,
            model_class="excluded_from_bundle",
            amount_usd=Decimal("5.00"),
            idempotency_key="req-excl-1",
            now=now,
            redis_client=fake_redis,
        )
        assert r_excl["applied_usd"] == Decimal("0.00")
        assert r_excl["remainder_to_bill_usd"] == Decimal("5.00")
        assert r_excl["hard_stopped"] is True

        # 4) Idempotent replay on req-oss-1 returns original result without double-deducting
        r_replay = scoped_credits.consume_bundle_scoped_credits(
            org,
            model_class="oss_flagship",
            amount_usd=Decimal("30.00"),
            idempotency_key="req-oss-1",
            now=now,
            redis_client=fake_redis,
        )
        assert r_replay["idempotent_replay"] is True
        assert r_replay["applied_usd"] == Decimal("30.00")
        assert g_oss.remaining_balance_usd == Decimal("20.000000")

    def test_zero_debt_invariant_on_oss_only_org_attempting_frontier_and_overdraw(
        self, scoped_store
    ):
        org = SimpleNamespace(pk="org-tier-b")
        now = datetime(2030, 6, 5, 12, 0, 0, tzinfo=UTC)
        fake_redis = _InMemoryFakeRedis()

        g_oss = scoped_store.add_grant(
            organization=org,
            name="OSS Tier A Pool",
            eligible_categories=["oss_bundle"],
            monthly_amount_usd=Decimal("10.00"),
            remaining_balance_usd=Decimal("2.50"),
            expires_at=datetime(2030, 7, 1, tzinfo=UTC),
        )

        # Frontier call on OSS-only org draws 0 — NEVER touches oss_bundle!
        r_front = scoped_credits.consume_bundle_scoped_credits(
            org,
            model_class="frontier",
            amount_usd=Decimal("1.00"),
            idempotency_key="req-oss-org-frontier",
            now=now,
            billing_mode="bundle_only",
            redis_client=fake_redis,
        )
        assert r_front["applied_usd"] == Decimal("0.00")
        assert r_front["remainder_to_bill_usd"] == Decimal("1.00")
        assert r_front["hard_stopped"] is True
        assert g_oss.remaining_balance_usd == Decimal("2.50")

        # Overdraw attempt (100 USD against 2.50 USD remaining) clamps cleanly to 0.000000 (ZERO debt!)
        r_over = scoped_credits.consume_bundle_scoped_credits(
            org,
            model_class="oss_flash",
            amount_usd=Decimal("100.00"),
            idempotency_key="req-oss-overdraw",
            now=now,
            billing_mode="bundle_only",
            redis_client=fake_redis,
        )
        assert r_over["applied_usd"] == Decimal("2.50")
        assert r_over["remainder_to_bill_usd"] == Decimal("97.50")
        assert r_over["hard_stopped"] is True
        assert g_oss.remaining_balance_usd == Decimal("0.000000")

    def test_idempotent_bundle_expiry_sweep_and_config_driven_expire_at(
        self, scoped_store, monkeypatch
    ):
        # Config-driven: no hardcoded promo expiry date when env/settings unset!
        monkeypatch.delenv("BUNDLE_PROMO_EXPIRE_AT", raising=False)
        monkeypatch.delenv("PROMO_EXPIRE_AT", raising=False)
        assert scoped_credits.configured_bundle_promo_expire_at() is None

        monkeypatch.setenv("BUNDLE_PROMO_EXPIRE_AT", "2028-06-30T23:59:59Z")
        assert scoped_credits.configured_bundle_promo_expire_at() == datetime(
            2028, 6, 30, 23, 59, 59, tzinfo=UTC
        )
        monkeypatch.delenv("BUNDLE_PROMO_EXPIRE_AT", raising=False)

        org = SimpleNamespace(pk="org-promo-exp")
        expiry_at = datetime(2028, 6, 15, 0, 0, 0, tzinfo=UTC)

        # Promotional grant expiring at expiry_at
        g_promo = scoped_store.add_grant(
            organization=org,
            name="Promo OSS Pool Tranche 2",
            eligible_categories=["oss_bundle"],
            monthly_amount_usd=Decimal("120.00"),
            remaining_balance_usd=Decimal("73.42"),
            expires_at=expiry_at,
        )
        # Paid grant expiring next month (MUST NOT be expired at expiry_at!)
        g_paid = scoped_store.add_grant(
            organization=org,
            name="Paid All-Models Next Month",
            eligible_categories=["all_models_bundle"],
            monthly_amount_usd=Decimal("80.00"),
            remaining_balance_usd=Decimal("80.00"),
            expires_at=datetime(2028, 7, 1, 0, 0, 0, tzinfo=UTC),
        )
        # Non-bundle grant expired one day earlier (MUST NOT be swept by bundle-only sweep!)
        g_observe = scoped_store.add_grant(
            organization=org,
            name="Startup Observe",
            eligible_categories=["observe"],
            monthly_amount_usd=Decimal("100.00"),
            remaining_balance_usd=Decimal("40.00"),
            expires_at=datetime(2028, 6, 14, 0, 0, 0, tzinfo=UTC),
        )

        # Before expiry_at -> nothing swept
        pre = scoped_credits.expire_bundle_scoped_credits(
            now=expiry_at - timedelta(seconds=1)
        )
        assert pre["expired_count"] == 0
        assert g_promo.active is True
        assert g_promo.remaining_balance_usd == Decimal("73.42")

        # Exactly at expiry_at -> promo swept, zeroed, deactivated, auto_charged=False
        first_sweep = scoped_credits.expire_bundle_scoped_credits(now=expiry_at)
        assert first_sweep["expired_count"] == 1
        assert first_sweep["total_expired_usd"] == Decimal("73.420000")
        assert first_sweep["expired_grant_ids"] == [g_promo.id]
        assert first_sweep["auto_charged"] is False
        assert g_promo.active is False
        assert g_promo.remaining_balance_usd == Decimal("0.000000")
        assert g_paid.active is True
        assert g_paid.remaining_balance_usd == Decimal("80.00")
        assert g_observe.active is True
        assert g_observe.remaining_balance_usd == Decimal("40.00")
        assert len(scoped_store.entries) == 1
        assert scoped_store.entries[0].entry_type == ScopedCreditEntryTypeChoices.EXPIRE
        assert scoped_store.entries[0].amount_usd == Decimal("-73.420000")
        assert scoped_store.entries[0].balance_after_usd == Decimal("0.000000")

        # Re-running the sweep is 100% idempotent (0 new expirations, 0 duplicate ledger entries)
        second_sweep = scoped_credits.expire_bundle_scoped_credits(
            now=expiry_at + timedelta(minutes=5)
        )
        assert second_sweep["expired_count"] == 0
        assert len(scoped_store.entries) == 1

    def test_revoke_org_bundle_grants_instantly_zeroes_only_bundle_grants(
        self, scoped_store
    ):
        org = SimpleNamespace(pk="org-dispute-rev")
        g_oss = scoped_store.add_grant(
            organization=org,
            name="OSS Bundle",
            eligible_categories=["oss_bundle"],
            monthly_amount_usd=Decimal("100.00"),
            remaining_balance_usd=Decimal("80.00"),
        )
        g_max = scoped_store.add_grant(
            organization=org,
            name="Frontier Bundle",
            eligible_categories=["all_models_bundle"],
            monthly_amount_usd=Decimal("80.00"),
            remaining_balance_usd=Decimal("65.00"),
        )
        g_obs = scoped_store.add_grant(
            organization=org,
            name="Observe Credits",
            eligible_categories=["observe"],
            monthly_amount_usd=Decimal("500.00"),
            remaining_balance_usd=Decimal("500.00"),
        )

        res = scoped_credits.revoke_org_bundle_grants(
            org, reason="charge.dispute.created", reference_id="dp_123"
        )
        assert res["revoked_count"] == 2
        assert res["revoked_usd"] == Decimal("145.000000")
        assert g_oss.active is False and g_oss.remaining_balance_usd == Decimal(
            "0.000000"
        )
        assert g_max.active is False and g_max.remaining_balance_usd == Decimal(
            "0.000000"
        )
        assert g_obs.active is True and g_obs.remaining_balance_usd == Decimal("500.00")


# ── 3. FREEZE_OSS_BUNDLE_PROMO Instant Kill-Switch & Redis Sync ─────────────


class TestFreezeOssBundlePromoKillSwitch:
    def test_redis_flag_sync_and_env_setting_kill_switch(self, monkeypatch):
        fake_redis = _InMemoryFakeRedis()
        monkeypatch.delenv("FREEZE_OSS_BUNDLE_PROMO", raising=False)

        assert money_freeze.BUNDLE_FREEZE_PROMO_REDIS_KEY == "bundle:freeze:promo"
        assert money_freeze.is_oss_bundle_promo_frozen(redis_client=fake_redis) is False
        assert money_freeze.bundle_promo_freeze_reason(redis_client=fake_redis) == ""

        # Flip kill-switch ON -> writes Redis key `bundle:freeze:promo` = "1"
        res_on = money_freeze.set_oss_bundle_promo_freeze(
            True,
            reason="abuse_spike",
            actor="operator@example.invalid",
            redis_client=fake_redis,
        )
        assert res_on["frozen"] is True
        assert res_on["redis_key"] == "bundle:freeze:promo"
        assert fake_redis.get("bundle:freeze:promo") == b"1"
        assert money_freeze.is_oss_bundle_promo_frozen(redis_client=fake_redis) is True
        assert (
            money_freeze.bundle_promo_freeze_reason(redis_client=fake_redis)
            == money_freeze.OSS_BUNDLE_PROMO_FROZEN
        )

        # Flip kill-switch OFF -> deletes Redis key `bundle:freeze:promo`
        res_off = money_freeze.set_oss_bundle_promo_freeze(
            False,
            reason="mitigated",
            actor="operator@example.invalid",
            redis_client=fake_redis,
        )
        assert res_off["frozen"] is False
        assert fake_redis.get("bundle:freeze:promo") is None
        assert money_freeze.is_oss_bundle_promo_frozen(redis_client=fake_redis) is False

        # Env var FREEZE_OSS_BUNDLE_PROMO=1 syncs cleanly to Redis
        monkeypatch.setenv("FREEZE_OSS_BUNDLE_PROMO", "1")
        assert money_freeze.is_oss_bundle_promo_frozen(redis_client=fake_redis) is True
        assert (
            money_freeze.sync_oss_bundle_promo_freeze_to_redis(redis_client=fake_redis)
            is True
        )
        assert fake_redis.get("bundle:freeze:promo") == b"1"

        # Unset env var and re-sync clears Redis flag
        monkeypatch.delenv("FREEZE_OSS_BUNDLE_PROMO", raising=False)
        assert (
            money_freeze.sync_oss_bundle_promo_freeze_to_redis(redis_client=fake_redis)
            is False
        )
        assert fake_redis.get("bundle:freeze:promo") is None

    def test_kill_switch_blocks_promo_consumption_while_paid_bundle_still_works(
        self, scoped_store, monkeypatch
    ):
        fake_redis = _InMemoryFakeRedis()
        monkeypatch.delenv("FREEZE_OSS_BUNDLE_PROMO", raising=False)
        org = SimpleNamespace(pk="org-freeze-test")
        now = datetime(2028, 6, 5, 12, 0, 0, tzinfo=UTC)

        g_promo = scoped_store.add_grant(
            organization=org,
            name="Promo OSS Bundle",
            eligible_categories=["oss_bundle"],
            monthly_amount_usd=Decimal("120.00"),
            remaining_balance_usd=Decimal("120.00"),
            expires_at=datetime(2028, 6, 15, tzinfo=UTC),
        )
        g_paid = scoped_store.add_grant(
            organization=org,
            name="Paid All-Models Frontier",
            eligible_categories=["all_models_bundle"],
            monthly_amount_usd=Decimal("80.00"),
            remaining_balance_usd=Decimal("80.00"),
            expires_at=datetime(2028, 7, 1, tzinfo=UTC),
        )

        # Activate instant kill-switch via Redis
        money_freeze.set_oss_bundle_promo_freeze(
            True, reason="emergency_cap", redis_client=fake_redis
        )

        # Promo OSS request is immediately blocked
        blocked = scoped_credits.consume_bundle_scoped_credits(
            org,
            model_class="oss_flagship",
            amount_usd=Decimal("10.00"),
            idempotency_key="req-frozen-promo-1",
            now=now,
            is_promo_request=True,
            redis_client=fake_redis,
        )
        assert blocked["frozen"] is True
        assert blocked["freeze_reason"] == money_freeze.OSS_BUNDLE_PROMO_FROZEN
        assert blocked["applied_usd"] == Decimal("0.00")
        assert blocked["hard_stopped"] is True
        assert g_promo.remaining_balance_usd == Decimal("120.00")

        # Even without is_promo_request=True, a promo-named grant is skipped when frozen!
        skipped_promo = scoped_credits.consume_bundle_scoped_credits(
            org,
            model_class="oss_flagship",
            amount_usd=Decimal("10.00"),
            idempotency_key="req-frozen-promo-2",
            now=now,
            allow_all_models_fallback_for_oss=False,
            redis_client=fake_redis,
        )
        assert skipped_promo["frozen"] is True
        assert skipped_promo["applied_usd"] == Decimal("0.00")
        assert g_promo.remaining_balance_usd == Decimal("120.00")

        # Paid non-promo Frontier grant still works normally while promo is frozen!
        paid_ok = scoped_credits.consume_bundle_scoped_credits(
            org,
            model_class="frontier",
            amount_usd=Decimal("15.00"),
            idempotency_key="req-paid-frontier-1",
            now=now,
            redis_client=fake_redis,
        )
        assert paid_ok["frozen"] is False
        assert paid_ok["applied_usd"] == Decimal("15.00")
        assert g_paid.remaining_balance_usd == Decimal("65.000000")

    def test_django_setting_and_fail_closed_redis_error_and_oss_spillover_order(
        self, scoped_store, monkeypatch
    ):
        from django.test import override_settings

        fake_redis = _InMemoryFakeRedis()
        monkeypatch.delenv("FREEZE_OSS_BUNDLE_PROMO", raising=False)

        with override_settings(FREEZE_OSS_BUNDLE_PROMO=True):
            assert (
                money_freeze.is_oss_bundle_promo_frozen(redis_client=fake_redis) is True
            )

        class _BrokenRedis:
            def get(self, _key):
                raise ConnectionError("redis down")

        assert (
            money_freeze.is_oss_bundle_promo_frozen(
                redis_client=_BrokenRedis(), fail_closed_on_redis_error=True
            )
            is True
        )

        # Multi-pool OSS spillover draws oss_bundle FIRST, then all_models_bundle SECOND
        org = SimpleNamespace(pk="org-spill-multi")
        now = datetime(2028, 6, 5, 12, 0, 0, tzinfo=UTC)
        g_oss = scoped_store.add_grant(
            organization=org,
            name="OSS Bundle Pool",
            eligible_categories=["oss_bundle"],
            monthly_amount_usd=Decimal("10.00"),
            remaining_balance_usd=Decimal("10.00"),
        )
        g_max = scoped_store.add_grant(
            organization=org,
            name="Frontier Pool",
            eligible_categories=["all_models_bundle"],
            monthly_amount_usd=Decimal("80.00"),
            remaining_balance_usd=Decimal("80.00"),
        )

        res = scoped_credits.consume_bundle_scoped_credits(
            org,
            model_class="oss_flagship",
            amount_usd=Decimal("25.00"),
            idempotency_key="req-spill-1",
            now=now,
            redis_client=fake_redis,
        )
        assert res["applied_usd"] == Decimal("25.00")
        assert res["remainder_to_bill_usd"] == Decimal("0.00")
        assert res["scopes_used"] == ["oss_bundle", "all_models_bundle"]
        assert g_oss.remaining_balance_usd == Decimal("0.000000")
        assert g_max.remaining_balance_usd == Decimal("65.000000")

    def test_paid_monthly_grant_not_frozen_and_broken_redis_fails_closed_in_consume(
        self, scoped_store, monkeypatch
    ):
        fake_redis = _InMemoryFakeRedis()
        monkeypatch.delenv("FREEZE_OSS_BUNDLE_PROMO", raising=False)
        org = SimpleNamespace(pk="org-paid-vs-promo")
        now = datetime(2028, 6, 5, 12, 0, 0, tzinfo=UTC)

        # Finding #6: Paid grant with a calendar month in its name must NOT be frozen by kill-switch!
        g_paid_named = scoped_store.add_grant(
            organization=org,
            name="June 2028 Paid OSS Bundle",
            eligible_categories=["oss_bundle"],
            monthly_amount_usd=Decimal("100.00"),
            remaining_balance_usd=Decimal("100.00"),
            expires_at=datetime(2028, 7, 1, tzinfo=UTC),
        )
        money_freeze.set_oss_bundle_promo_freeze(
            True, reason="promo_spike", redis_client=fake_redis
        )
        res_paid = scoped_credits.consume_bundle_scoped_credits(
            org,
            model_class="oss_flagship",
            amount_usd=Decimal("12.00"),
            idempotency_key="req-paid-named-1",
            now=now,
            is_promo_request=False,
            redis_client=fake_redis,
        )
        assert res_paid["frozen"] is False
        assert res_paid["applied_usd"] == Decimal("12.00")
        assert g_paid_named.remaining_balance_usd == Decimal("88.000000")

        # Finding #3: Broken explicit Redis client fails CLOSED for promo grants & promo requests!
        class _BrokenRedis:
            def get(self, _key):
                raise ConnectionError("redis unreachable")

        org_promo = SimpleNamespace(pk="org-promo-broken-redis")
        g_promo = scoped_store.add_grant(
            organization=org_promo,
            name="Free Tier Pool",
            eligible_categories=["oss_bundle"],
            monthly_amount_usd=Decimal("10.00"),
            remaining_balance_usd=Decimal("10.00"),
            expires_at=datetime(2028, 6, 15, tzinfo=UTC),
        )
        res_broken = scoped_credits.consume_bundle_scoped_credits(
            org_promo,
            model_class="oss_flash",
            amount_usd=Decimal("1.00"),
            idempotency_key="req-broken-redis-1",
            now=now,
            is_promo_request=True,
            redis_client=_BrokenRedis(),
        )
        assert res_broken["frozen"] is True
        assert res_broken["applied_usd"] == Decimal("0.00")
        assert res_broken["hard_stopped"] is True
        assert g_promo.remaining_balance_usd == Decimal("10.00")

        # Even without is_promo_request=True, explicit broken Redis fails closed on promo-tagged grants
        res_broken_grant = scoped_credits.consume_bundle_scoped_credits(
            org_promo,
            model_class="oss_flash",
            amount_usd=Decimal("1.00"),
            idempotency_key="req-broken-redis-2",
            now=now,
            is_promo_request=False,
            redis_client=_BrokenRedis(),
        )
        assert res_broken_grant["frozen"] is True
        assert res_broken_grant["applied_usd"] == Decimal("0.00")
        assert g_promo.remaining_balance_usd == Decimal("10.00")

        # Default fail_closed_on_redis_error=True without explicit kwarg!
        assert (
            money_freeze.is_oss_bundle_promo_frozen(redis_client=_BrokenRedis()) is True
        )
        assert (
            money_freeze.bundle_promo_freeze_reason(redis_client=_BrokenRedis())
            == money_freeze.OSS_BUNDLE_PROMO_FROZEN
        )

    def test_idempotency_key_exact_org_namespaced_no_prefix_ambiguity(
        self, scoped_store, monkeypatch
    ):
        fake_redis = _InMemoryFakeRedis()
        monkeypatch.delenv("FREEZE_OSS_BUNDLE_PROMO", raising=False)
        now = datetime(2030, 6, 5, 12, 0, 0, tzinfo=UTC)

        org_a = SimpleNamespace(pk="org-idem-a")
        org_b = SimpleNamespace(pk="org-idem-b")

        g_a = scoped_store.add_grant(
            organization=org_a,
            name="Org A OSS Bundle",
            eligible_categories=["oss_bundle"],
            monthly_amount_usd=Decimal("100.00"),
            remaining_balance_usd=Decimal("100.00"),
        )
        g_b = scoped_store.add_grant(
            organization=org_b,
            name="Org B OSS Bundle",
            eligible_categories=["oss_bundle"],
            monthly_amount_usd=Decimal("100.00"),
            remaining_balance_usd=Decimal("100.00"),
        )

        # Prefix-overlapping keys on same org MUST NOT collide ("req-1", "req-10", "req-1#g1")
        r1 = scoped_credits.consume_bundle_scoped_credits(
            org_a,
            model_class="oss_flagship",
            amount_usd=Decimal("5.00"),
            idempotency_key="req-10",
            now=now,
            redis_client=fake_redis,
        )
        r2 = scoped_credits.consume_bundle_scoped_credits(
            org_a,
            model_class="oss_flagship",
            amount_usd=Decimal("7.00"),
            idempotency_key="req-1",
            now=now,
            redis_client=fake_redis,
        )
        r3 = scoped_credits.consume_bundle_scoped_credits(
            org_a,
            model_class="oss_flagship",
            amount_usd=Decimal("3.00"),
            idempotency_key=f"req-1#g{g_a.id}",
            now=now,
            redis_client=fake_redis,
        )
        assert r1["idempotent_replay"] is False and r1["applied_usd"] == Decimal("5.00")
        assert r2["idempotent_replay"] is False and r2["applied_usd"] == Decimal("7.00")
        assert r3["idempotent_replay"] is False and r3["applied_usd"] == Decimal("3.00")
        assert g_a.remaining_balance_usd == Decimal("85.000000")

        # Exact replay of "req-1" returns $7.00 without touching "req-10" or "req-1#g..."
        r2_replay = scoped_credits.consume_bundle_scoped_credits(
            org_a,
            model_class="oss_flagship",
            amount_usd=Decimal("7.00"),
            idempotency_key="req-1",
            now=now,
            redis_client=fake_redis,
        )
        assert r2_replay["idempotent_replay"] is True
        assert r2_replay["applied_usd"] == Decimal("7.00")
        assert g_a.remaining_balance_usd == Decimal("85.000000")

        # Same raw idempotency_key on Org B MUST NOT collide with Org A!
        rb = scoped_credits.consume_bundle_scoped_credits(
            org_b,
            model_class="oss_flagship",
            amount_usd=Decimal("11.00"),
            idempotency_key="req-1",
            now=now,
            redis_client=fake_redis,
        )
        assert rb["idempotent_replay"] is False
        assert rb["applied_usd"] == Decimal("11.00")
        assert g_b.remaining_balance_usd == Decimal("89.000000")

        # Same exact org-namespaced guarantee holds in generic consume_scoped_credits too!
        g_obs_a = scoped_store.add_grant(
            organization=org_a,
            name="Org A Observe",
            eligible_categories=["observe"],
            monthly_amount_usd=Decimal("50.00"),
            remaining_balance_usd=Decimal("50.00"),
        )
        g_obs_b = scoped_store.add_grant(
            organization=org_b,
            name="Org B Observe",
            eligible_categories=["observe"],
            monthly_amount_usd=Decimal("50.00"),
            remaining_balance_usd=Decimal("50.00"),
        )
        ca1 = scoped_credits.consume_scoped_credits(
            org_a, "observe", Decimal("4.00"), idempotency_key="obs-10", now=now
        )
        ca2 = scoped_credits.consume_scoped_credits(
            org_a, "observe", Decimal("6.00"), idempotency_key="obs-1", now=now
        )
        cb1 = scoped_credits.consume_scoped_credits(
            org_b, "observe", Decimal("9.00"), idempotency_key="obs-1", now=now
        )
        assert ca1["idempotent_replay"] is False and ca2["idempotent_replay"] is False
        assert cb1["idempotent_replay"] is False
        assert g_obs_a.remaining_balance_usd == Decimal("40.000000")
        assert g_obs_b.remaining_balance_usd == Decimal("41.000000")

    def test_legacy_split_idempotency_base_row_required_no_false_replay(
        self, scoped_store, monkeypatch
    ):
        monkeypatch.delenv("FREEZE_OSS_BUNDLE_PROMO", raising=False)
        now = datetime(2030, 6, 5, 12, 0, 0, tzinfo=UTC)
        org = SimpleNamespace(pk="org-legacy-split")
        g1 = scoped_store.add_grant(
            organization=org,
            name="Grant 1",
            eligible_categories=["observe"],
            monthly_amount_usd=Decimal("100.00"),
            remaining_balance_usd=Decimal("100.00"),
        )
        g2 = scoped_store.add_grant(
            organization=org,
            name="Grant 2",
            eligible_categories=["observe"],
            monthly_amount_usd=Decimal("100.00"),
            remaining_balance_usd=Decimal("100.00"),
        )

        # Case 1: Standalone legacy key "req#g<g2.id>" has NO base "req" row,
        # so consuming "req" MUST NOT falsely replay it.
        scoped_store.entries.append(
            _InMemoryLedgerEntry(
                grant=g2,
                organization=org,
                entry_type=ScopedCreditEntryTypeChoices.CONSUME,
                category="observe",
                amount_usd=Decimal("-7.000000"),
                balance_after_usd=Decimal("93.000000"),
                idempotency_key=f"req#g{g2.id}",
                reference_id="",
                metadata={
                    "request_idempotency_key": f"req#g{g2.id}",
                    "requested_amount_usd": "7.000000",
                },
            )
        )
        g2.remaining_balance_usd = Decimal("93.000000")

        r_new = scoped_credits.consume_scoped_credits(
            org, "observe", Decimal("5.00"), idempotency_key="req", now=now
        )
        assert r_new["idempotent_replay"] is False
        assert r_new["applied_usd"] == Decimal("5.000000")
        assert g1.remaining_balance_usd == Decimal("95.000000")
        assert g2.remaining_balance_usd == Decimal("93.000000")

        # Case 2: True legacy split ("leg" + "leg#g<g2.id>") replayed by "leg"
        # MUST replay and return the combined applied amount.
        scoped_store.entries.append(
            _InMemoryLedgerEntry(
                grant=g1,
                organization=org,
                entry_type=ScopedCreditEntryTypeChoices.CONSUME,
                category="observe",
                amount_usd=Decimal("-4.000000"),
                balance_after_usd=Decimal("91.000000"),
                idempotency_key="leg",
                reference_id="",
                metadata={
                    "request_idempotency_key": "leg",
                    "requested_amount_usd": "10.000000",
                },
            )
        )
        scoped_store.entries.append(
            _InMemoryLedgerEntry(
                grant=g2,
                organization=org,
                entry_type=ScopedCreditEntryTypeChoices.CONSUME,
                category="observe",
                amount_usd=Decimal("-6.000000"),
                balance_after_usd=Decimal("87.000000"),
                idempotency_key=f"leg#g{g2.id}",
                reference_id="",
                metadata={
                    "request_idempotency_key": "leg",
                    "requested_amount_usd": "10.000000",
                },
            )
        )
        g1.remaining_balance_usd = Decimal("91.000000")
        g2.remaining_balance_usd = Decimal("87.000000")

        r_replay = scoped_credits.consume_scoped_credits(
            org, "observe", Decimal("10.00"), idempotency_key="leg", now=now
        )
        assert r_replay["idempotent_replay"] is True
        assert r_replay["applied_usd"] == Decimal("10.000000")
        assert g1.remaining_balance_usd == Decimal("91.000000")
        assert g2.remaining_balance_usd == Decimal("87.000000")


# ── 4. Bundle Eval Per-Run Fee Waiver (Atomic Redis Cap & CE No-Op) ─────────


class TestBundleEvalPerRunFeeWaiver:
    def test_ce_no_cloud_app_never_waives_base_fee(self, monkeypatch):
        fake_redis = _InMemoryFakeRedis()
        monkeypatch.setattr(scoped_credits.apps, "ready", False, raising=False)
        fee, waived = scoped_credits.resolve_eval_per_run_fee_for_org(
            "org-ce", 0.0005, idempotency_key="run-1", redis_client=fake_redis
        )
        assert fee == 0.0005
        assert waived is False

    def test_atomic_monthly_waiver_cap_idempotency_and_redis_failsafe(
        self, monkeypatch
    ):
        fake_redis = _InMemoryFakeRedis()
        now = datetime(2028, 6, 10, 12, 0, 0, tzinfo=UTC)

        # Install synthetic ee.cloud.billing.packs returning a 2-run monthly waiver
        for mod_name in ("ee.cloud", "ee.cloud.billing"):
            if mod_name not in sys.modules:
                pkg = types.ModuleType(mod_name)
                pkg.__path__ = []
                monkeypatch.setitem(sys.modules, mod_name, pkg)
        packs_mod = types.ModuleType("ee.cloud.billing.packs")
        packs_mod.get_org_eval_fee_waiver = lambda *, org_id: {
            "pack_slug": "tier_a" if org_id == "org-bundle" else None,
            "eval_per_run_fee_usd": Decimal("0.0005"),
            "waived_eval_runs_monthly": 2 if org_id == "org-bundle" else 0,
        }
        monkeypatch.setitem(sys.modules, "ee.cloud.billing.packs", packs_mod)
        monkeypatch.setattr(scoped_credits.apps, "ready", True, raising=False)
        monkeypatch.setattr(
            scoped_credits.apps,
            "is_installed",
            lambda name: name == "ee.cloud.control_plane",
        )

        # Org without bundle gets charged full fee immediately
        fee_none, waived_none = scoped_credits.resolve_eval_per_run_fee_for_org(
            "org-plain", 0.0005, idempotency_key="r0", now=now, redis_client=fake_redis
        )
        assert fee_none == 0.0005 and waived_none is False

        # Run 1 waived (1/2)
        f1, w1 = scoped_credits.resolve_eval_per_run_fee_for_org(
            "org-bundle", 0.0005, idempotency_key="r1", now=now, redis_client=fake_redis
        )
        assert f1 == 0.0 and w1 is True

        # Idempotent retry of run 1 stays waived WITHOUT consuming run 2!
        f1_dup, w1_dup = scoped_credits.resolve_eval_per_run_fee_for_org(
            "org-bundle", 0.0005, idempotency_key="r1", now=now, redis_client=fake_redis
        )
        assert f1_dup == 0.0 and w1_dup is True

        # Run 2 waived (2/2)
        f2, w2 = scoped_credits.resolve_eval_per_run_fee_for_org(
            "org-bundle", 0.0005, idempotency_key="r2", now=now, redis_client=fake_redis
        )
        assert f2 == 0.0 and w2 is True

        # Run 3 exceeds monthly waiver cap (2/2 used) -> charges full base fee!
        f3, w3 = scoped_credits.resolve_eval_per_run_fee_for_org(
            "org-bundle", 0.0005, idempotency_key="r3", now=now, redis_client=fake_redis
        )
        assert f3 == 0.0005 and w3 is False

        # Next month resets monthly waiver bucket cleanly!
        next_month = datetime(2028, 7, 1, 0, 1, 0, tzinfo=UTC)
        f_next, w_next = scoped_credits.resolve_eval_per_run_fee_for_org(
            "org-bundle",
            0.0005,
            idempotency_key="r-next-1",
            now=next_month,
            redis_client=fake_redis,
        )
        assert f_next == 0.0 and w_next is True

        # Broken Redis fails safe to base fee (never crashes eval or grants unbounded waivers)
        class _BrokenRedis:
            def eval(self, *args, **kwargs):
                raise ConnectionError("redis down")

        f_err, w_err = scoped_credits.resolve_eval_per_run_fee_for_org(
            "org-bundle",
            0.0005,
            idempotency_key="r-err",
            now=next_month,
            redis_client=_BrokenRedis(),
        )
        assert f_err == 0.0005 and w_err is False
