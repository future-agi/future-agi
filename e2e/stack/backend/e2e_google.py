"""Browser-scoped Cloud and fresh-signup fixtures, installed only in the E2E image."""

import json
import secrets
import time
from contextvars import ContextVar

from accounts.views.signup import user_signup
from django.db.models.query import QuerySet
from django.http import Http404
from django.views.decorators.csrf import csrf_exempt
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from tfc.views.deployment import DeploymentInfoView
from tfc.views.setup_checks import SetupChecksView

CLOUD_FIXTURE_USER_AGENTS = frozenset(
    {"FutureAGI-E2E-Google-Fixture", "FutureAGI-E2E-Cloud-Billing"}
)
CLOUD_BILLING_USER_AGENT = "FutureAGI-E2E-Cloud-Billing"
FRESH_SIGNUP_USER_AGENT = "FutureAGI-E2E-Fresh-Signup"
SDK_E2E_EMAIL_PREFIX = "sdk-e2e-"
SDK_E2E_EMAIL_SUFFIX = "@futureagi.com"

_fresh_signup_override: ContextVar[bool] = ContextVar(
    "e2e_fresh_signup_override", default=False
)
_orig_queryset_exists = QuerySet.exists


def _e2e_queryset_exists(self):
    # Bypass only user_signup's unfiltered User.objects.using("default").exists()
    # owner check during FutureAGI-E2E-Fresh-Signup requests; filtered checks
    # such as email uniqueness still hit Postgres normally.
    if (
        _fresh_signup_override.get()
        and self.model._meta.label == "accounts.User"
        and not self.query.where.children
    ):
        return False
    return _orig_queryset_exists(self)


QuerySet.exists = _e2e_queryset_exists


class GoogleFixtureDeploymentInfoView(DeploymentInfoView):
    def get(self, request, *args, **kwargs):
        response = super().get(request, *args, **kwargs)
        # Only owned Cloud-surface flows use these synthetic browser identities. Keep the
        # ordinary OSS deployment-info response for every other browser and API caller.
        ua = request.headers.get("User-Agent")
        if ua in CLOUD_FIXTURE_USER_AGENTS:
            response.data = {
                **response.data,
                "result": {**response.data["result"], "mode": "cloud"},
            }
        elif ua == FRESH_SIGNUP_USER_AGENT:
            response.data = {
                **response.data,
                "result": {**response.data["result"], "account_exists": False},
            }
        return response


class FreshSignupSetupChecksView(SetupChecksView):
    """Presents a pre-owner first-run state ONLY for FutureAGI-E2E-Fresh-Signup."""

    def get(self, request, *args, **kwargs):
        response = super().get(request, *args, **kwargs)
        if (
            request.headers.get("User-Agent") == FRESH_SIGNUP_USER_AGENT
            and isinstance(getattr(response, "data", None), dict)
            and isinstance(response.data.get("result"), dict)
        ):
            response.data = {
                **response.data,
                "result": {**response.data["result"], "account_exists": False},
            }
        return response


def _is_sdk_e2e_signup(request) -> bool:
    """Allow futureagi-sdk's sdkgen/local_api_key.py --signup on the shared E2E stack."""
    if request.method != "POST":
        return False
    try:
        payload = json.loads(request.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    email = payload.get("email")
    return (
        isinstance(email, str)
        and email.startswith(SDK_E2E_EMAIL_PREFIX)
        and email.endswith(SDK_E2E_EMAIL_SUFFIX)
    )


@csrf_exempt
def fresh_signup(request, *args, **kwargs):
    """Allows AUTH-E2E-004's synthetic browser and futureagi-sdk's E2E signup
    helper to exercise real password first_signup on a shared E2E DB where
    prior specs already created users. Every other caller still hits the
    unmodified closed-signup gate (403 SIGNUP_CLOSED)."""
    if request.headers.get(
        "User-Agent"
    ) != FRESH_SIGNUP_USER_AGENT and not _is_sdk_e2e_signup(request):
        return user_signup(request, *args, **kwargs)
    token = _fresh_signup_override.set(True)
    try:
        return user_signup(request, *args, **kwargs)
    finally:
        _fresh_signup_override.reset(token)


class CloudBillingFixtureUsageView(APIView):
    """Serves empty/synthetic Usage Summary V2 shell payloads ONLY for the E2E Cloud-Billing
    browser identity so Settings -> Usage & Billing renders the real SimulationRunLimitCard
    without cloud-overlay endpoints. Ordinary callers still receive 404. An organization a flow
    put on the Billing V2 fixture below (seeded through BillingV2FixtureStateView) gets its
    plan, add-on fees and credit instead; every other caller keeps the shell unchanged."""

    # Default authentication only resolves who is asking; an anonymous caller still gets the shell.
    permission_classes = []
    kind = "overview"

    def get(self, request, *args, **kwargs):
        if request.headers.get("User-Agent") != CLOUD_BILLING_USER_AGENT:
            raise Http404
        state = _billing_v2_state(_request_org_id(request))
        if state is not None:
            return Response({"result": _billing_v2_usage(self.kind, state)})
        if self.kind == "notifications":
            return Response({"result": {"banners": []}})
        if self.kind == "time_series":
            return Response({"result": {"series": []}})
        if self.kind == "workspace_breakdown":
            return Response({"result": {"workspaces": []}})
        if self.kind == "billing_overview":
            return Response(
                {
                    "result": {
                        "plan": "payg",
                        "period": "2026-12",
                        "total": 0.76,
                        "line_items": [],
                    }
                }
            )
        if self.kind == "budgets":
            return Response({"result": {"budgets": []}})
        if self.kind == "invoices":
            return Response({"result": {"invoices": []}})
        if self.kind == "payment_methods":
            return Response({"result": []})
        if self.kind == "plans_and_addons":
            return Response({"result": {"billing_interval": "monthly"}})
        return Response(
            {
                "result": {
                    "plan": "payg",
                    "billing_period_start": "2026-12-01",
                    "billing_period_end": "2026-12-31",
                    "total_with_platform": 0.76,
                    "total_estimated_cost": 0.76,
                    "platform_fee": 0,
                    "dimensions": [
                        {
                            "key": "text_sim_tokens",
                            "display_name": "Text Simulation",
                            "current_usage": 480000,
                            "current_usage_raw": 480000,
                            "projected_usage": 720000,
                            "free_allowance": 100000,
                            "estimated_cost": 0.76,
                            "display_unit": "tokens",
                            "tier_breakdown": [
                                {
                                    "range": "0 - 100K",
                                    "usage": 100000,
                                    "rate": "$0",
                                    "cost": 0,
                                },
                                {
                                    "range": "100K+",
                                    "usage": 380000,
                                    "rate": "$0.000002",
                                    "cost": 0.76,
                                },
                            ],
                        },
                        {
                            "key": "voice_sim_minutes",
                            "display_name": "Voice Simulation",
                            "current_usage": 24,
                            "current_usage_raw": 24,
                            "projected_usage": 40,
                            "free_allowance": 100,
                            "estimated_cost": 0,
                            "display_unit": "minutes",
                            "tier_breakdown": [
                                {
                                    "range": "0 - 100",
                                    "usage": 24,
                                    "rate": "$0",
                                    "cost": 0,
                                },
                            ],
                        },
                    ],
                }
            }
        )


# ── Billing V2 fixture: plans, add-ons, checkout and payment method ─────────────────────────────
#
# The public backend image has no Cloud billing (Stripe and the plan catalog live in the private
# Cloud overlay), so the Plans & Pricing, Billing and Usage & Billing pages have nothing to read
# there. For the Cloud-Billing browser identity only, and only for an organization a flow seeded
# through ``usage/e2e/billing-v2/state/``, these views answer the Billing V2 routes the pages call
# with a deterministic billing account kept per organization in the Django cache (Redis, shared by
# every web worker). Checkout is a test page served here instead of Stripe Checkout: the upgrade
# hands the browser its URL, the customer pays there with the test card and is sent back to the
# app's own return URL, which confirms the session as it would a Stripe one. No Stripe call, card
# data or price from the real catalog is involved: every price below is a neutral example value.

BILLING_V2_STATE_KEY = "e2e-billing-v2:org:{}"
BILLING_V2_CHECKOUT_KEY = "e2e-billing-v2:checkout:{}"
BILLING_V2_CHECKOUT_PATH = "/usage/e2e/billing-v2/checkout/{}/"

BILLING_V2_PLANS = (
    {"key": "developer", "display_name": "Developer", "rank": 0, "monthly_usd": 0,
     "annual_usd": 0, "self_serve": True, "default_hard_cap_usd": None},
    {"key": "team", "display_name": "Team", "rank": 1, "monthly_usd": 40,
     "annual_usd": 400, "self_serve": True, "default_hard_cap_usd": 500},
    {"key": "business", "display_name": "Business", "rank": 2, "monthly_usd": 200,
     "annual_usd": 2000, "self_serve": True, "default_hard_cap_usd": 2000},
    {"key": "enterprise", "display_name": "Enterprise", "rank": 3, "monthly_usd": 0,
     "annual_usd": 0, "self_serve": False, "default_hard_cap_usd": None},
)
BILLING_V2_SECURITY_PACK = {
    "key": "security_pack",
    "display_name": "Security Pack",
    "monthly_usd": 50,
    "eligible_plans": ["team", "business"],
    "included_plans": ["enterprise"],
    "features": ["saml_sso", "audit_logs"],
}
BILLING_V2_SIGNUP_CREDIT_USD = 10
BILLING_V2_TEST_CARD = {"brand": "visa", "last4": "4242", "exp_month": 12, "exp_year": 2030}


def _billing_v2_plan(key):
    return next((p for p in BILLING_V2_PLANS if p["key"] == key), None)


def _request_org_id(request):
    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    org = getattr(request, "organization", None) or getattr(user, "organization", None)
    return str(org.pk) if org is not None else None


def _billing_v2_state(org_id):
    if not org_id:
        return None
    from django.core.cache import cache

    return cache.get(BILLING_V2_STATE_KEY.format(org_id))


def _billing_v2_save(org_id, state):
    from django.core.cache import cache

    cache.set(BILLING_V2_STATE_KEY.format(org_id), state, timeout=None)


def _billing_v2_period():
    import datetime as _dt

    today = _dt.datetime.now(_dt.timezone.utc).date()
    start = today.replace(day=1)
    nxt = (start + _dt.timedelta(days=32)).replace(day=1)
    return start, nxt - _dt.timedelta(days=1), nxt


def _billing_v2_fees(state):
    plan = _billing_v2_plan(state["plan"])
    plan_fee = plan["monthly_usd"] if plan else 0
    addon_fees = BILLING_V2_SECURITY_PACK["monthly_usd"] if state["security_pack"] else 0
    credit = min(state["credit_usd"], plan_fee + addon_fees)
    return plan_fee, addon_fees, credit


def _billing_v2_plans_reply(state):
    plan = _billing_v2_plan(state["plan"])
    plan_fee, addon_fees, _credit = _billing_v2_fees(state)
    pack = BILLING_V2_SECURITY_PACK
    return {
        "current_plan": state["plan"],
        "plan_v2": state["plan"],
        "plan_display_name": plan["display_name"],
        "billing_interval": state["interval"],
        "tiers": [
            {"key": p["key"], "display_name": p["display_name"],
             "platform_fee_monthly": p["monthly_usd"], "is_current": p["key"] == state["plan"],
             "features": {}}
            for p in BILLING_V2_PLANS
        ],
        "addons": [
            {"key": pack["key"], "display_name": pack["display_name"],
             "platform_fee_monthly": pack["monthly_usd"], "is_current": state["security_pack"],
             "features": {"eligible_plans": pack["eligible_plans"],
                          "included_plans": pack["included_plans"], "max_quantity": 1,
                          "purchase_enabled": True, "included_features": pack["features"]}},
        ],
        "pricing": {},
        "pricing_v2": {
            "plans": [dict(p) for p in BILLING_V2_PLANS],
            "addons": [{"key": pack["key"], "display_name": pack["display_name"],
                        "monthly_usd": pack["monthly_usd"], "features": pack["features"]}],
        },
        "security_pack_enabled": state["security_pack"],
        "burst_packs": 0,
        "hard_cap_usd": plan["default_hard_cap_usd"],
        "plan_minimum_usd": plan_fee,
        "addon_fees_usd": addon_fees,
        "allow_self_serve_addons": True,
        "allow_plan_change": True,
        "signup_credit_eligible": True,
        "isCustomPricing": False,
        "customDetails": None,
        "pending_cancel": False,
        "cancel_at": None,
        "plan_change_locked": False,
        "plan_change_locked_reason": None,
        "custom_contract": None,
        "scoped_credits": None,
        "has_payment_method": state["card"] is not None,
    }


def _billing_v2_usage(kind, state):
    if kind == "notifications":
        return {"banners": []}
    if kind == "time_series":
        return {"series": []}
    if kind == "workspace_breakdown":
        return {"workspaces": []}
    start, end, _nxt = _billing_v2_period()
    plan_fee, addon_fees, credit = _billing_v2_fees(state)
    total = plan_fee + addon_fees - credit
    return {
        "plan": state["plan"],
        "plan_display_name": _billing_v2_plan(state["plan"])["display_name"],
        "billing_period_start": start.isoformat(),
        "billing_period_end": end.isoformat(),
        "total_with_platform": total,
        "projected_total_usd": total,
        "total_estimated_cost": 0,
        "platform_fee": plan_fee,
        "plan_minimum_usd": plan_fee,
        "addon_fees_usd": addon_fees,
        "credits_applied": credit,
        "dimensions": [],
    }


def _billing_v2_overview(state):
    start, end, _nxt = _billing_v2_period()
    plan = _billing_v2_plan(state["plan"])
    plan_fee, addon_fees, credit = _billing_v2_fees(state)
    items = []
    if plan_fee:
        items.append({"description": f"{plan['display_name']} plan minimum", "amount": plan_fee})
    if addon_fees:
        items.append({"description": BILLING_V2_SECURITY_PACK["display_name"], "amount": addon_fees})
    if credit:
        items.append({"description": "Sign-up credit", "amount": -credit})
    return {
        "period": start.strftime("%B %Y"),
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "plan": state["plan"],
        "plan_v2": state["plan"],
        "plan_display_name": plan["display_name"],
        "line_items": items,
        "credits_applied": credit,
        "total": plan_fee + addon_fees - credit,
        "pending_cancel": False,
        "cancel_at": None,
        "custom_contract": None,
        "scoped_credits": None,
    }


def _billing_v2_record(state, event, **fields):
    state["events"].append({"event": event, **fields})


def _billing_v2_error(message, status=400):
    return Response({"status": False, "result": message}, status=status)


class BillingV2FixtureView(APIView):
    """Base for the Billing V2 routes: the Cloud-Billing browser identity of a seeded organization
    only. Any other caller, or an organization no flow seeded, gets 404 as on the public image."""

    permission_classes = [IsAuthenticated]

    def initial(self, request, *args, **kwargs):
        if request.headers.get("User-Agent") != CLOUD_BILLING_USER_AGENT:
            raise Http404
        super().initial(request, *args, **kwargs)
        self.org_id = _request_org_id(request)
        self.state = _billing_v2_state(self.org_id)
        if self.state is None and not getattr(self, "seeds", False):
            raise Http404

    def save(self):
        _billing_v2_save(self.org_id, self.state)


class BillingV2FixtureStateView(BillingV2FixtureView):
    """POST puts the caller's organization on the fixture as a new Developer customer (no card,
    the sign-up credit unused); GET reads the fixture's own record of that billing account."""

    seeds = True

    def post(self, request, *args, **kwargs):
        self.state = {
            "plan": "developer",
            "interval": "monthly",
            "card": None,
            "security_pack": False,
            "credit_usd": BILLING_V2_SIGNUP_CREDIT_USD,
            "events": [],
        }
        self.save()
        return Response({"result": self.state})

    def get(self, request, *args, **kwargs):
        if self.state is None:
            raise Http404
        return Response({"result": self.state})


class BillingV2PlansView(BillingV2FixtureView):
    def get(self, request, *args, **kwargs):
        return Response({"result": _billing_v2_plans_reply(self.state)})


class BillingV2OverviewView(BillingV2FixtureView):
    def get(self, request, *args, **kwargs):
        return Response({"result": _billing_v2_overview(self.state)})


class BillingV2EmptyListView(BillingV2FixtureView):
    """Invoices and budgets: a new customer has none yet."""

    key = "invoices"

    def get(self, request, *args, **kwargs):
        return Response({"result": {self.key: []}})


class BillingV2PaymentMethodsView(BillingV2FixtureView):
    def get(self, request, *args, **kwargs):
        card = self.state["card"]
        return Response({"result": [{**card, "is_default": True}] if card else []})


class BillingV2PreviewView(BillingV2FixtureView):
    """``plan/preview/``: the full monthly price today, no proration, renewing on the 1st."""

    def post(self, request, *args, **kwargs):
        key = request.data.get("plan")
        interval = request.data.get("billing_interval") or "monthly"
        if key == BILLING_V2_SECURITY_PACK["key"]:
            name, amount = BILLING_V2_SECURITY_PACK["display_name"], BILLING_V2_SECURITY_PACK["monthly_usd"]
            interval = "monthly"
        else:
            plan = _billing_v2_plan(key)
            if plan is None or not plan["self_serve"]:
                return _billing_v2_error("Unknown plan.")
            name = plan["display_name"]
            amount = plan["annual_usd"] if interval == "annual" else plan["monthly_usd"]
        start, end, nxt = _billing_v2_period()
        return Response({"result": {
            "target_plan": key,
            "target_plan_display_name": name,
            "estimated_charge_today_usd": amount,
            "recurring_usd": amount,
            "billing_interval": interval,
            "prorated": False,
            "next_renewal_date": nxt.isoformat(),
            "service_period_start": start.isoformat(),
            "service_period_end": end.isoformat(),
            "removed_addons": [],
            "lost_features": [],
        }}, status=201)


class BillingV2UpgradeView(BillingV2FixtureView):
    """``upgrade-to-payg/``. POST with a card on file changes the plan at once; without one it
    opens a checkout session and answers its URL. PUT confirms a paid session by its id and saves
    the card paid with as the default payment method."""

    def post(self, request, *args, **kwargs):
        key = request.data.get("plan")
        interval = request.data.get("billing_interval") or "monthly"
        plan = _billing_v2_plan(key)
        if plan is None or not plan["self_serve"] or key == "developer":
            return _billing_v2_error("Choose a paid self-serve plan.")
        if self.state["card"] is not None:
            self.state.update(plan=key, interval=interval)
            _billing_v2_record(self.state, "plan_changed", plan=key, billing_interval=interval)
            self.save()
            return Response({"result": {"plan": key, "status": "active"}})
        from django.core.cache import cache

        session_id = "cs_e2e_" + secrets.token_hex(12)
        origin = request.headers.get("Origin") or ""
        cache.set(BILLING_V2_CHECKOUT_KEY.format(session_id), {
            "org_id": self.org_id,
            "plan": key,
            "billing_interval": interval,
            "status": "open",
            "success_url": f"{origin}/dashboard/settings/pricing?upgrade=success&session_id={session_id}",
            "cancel_url": f"{origin}/dashboard/settings/pricing?upgrade=cancelled",
        }, timeout=None)
        _billing_v2_record(self.state, "checkout_opened", session_id=session_id, plan=key,
                           billing_interval=interval)
        self.save()
        return Response({"result": {
            "checkout_url": request.build_absolute_uri(BILLING_V2_CHECKOUT_PATH.format(session_id)),
            "session_id": session_id,
        }})

    def put(self, request, *args, **kwargs):
        from django.core.cache import cache

        session_id = request.data.get("session_id") or ""
        checkout = cache.get(BILLING_V2_CHECKOUT_KEY.format(session_id))
        if not checkout or checkout["org_id"] != self.org_id:
            return _billing_v2_error("Unknown checkout session.", status=404)
        if checkout["status"] != "complete":
            return _billing_v2_error("This checkout session is not paid.")
        self.state.update(plan=checkout["plan"], interval=checkout["billing_interval"],
                          card=checkout["card"])
        _billing_v2_record(self.state, "checkout_confirmed", session_id=session_id,
                           plan=checkout["plan"], card_id=checkout["card"]["id"])
        self.save()
        # Answered as Cloud answers a paid session whose subscription is still activating (202,
        # pending): the page then polls the plans route until the new plan shows. The plan is
        # already active here, so the first poll finds it.
        return Response({"result": {"plan": checkout["plan"], "status": "pending"}}, status=202)


class BillingV2AddonPreviewView(BillingV2FixtureView):
    """``addon/preview/``: what adding the Security Pack charges now. Nothing is recorded."""

    def post(self, request, *args, **kwargs):
        pack = BILLING_V2_SECURITY_PACK
        if request.data.get("addon") != pack["key"]:
            return _billing_v2_error("Unknown add-on.")
        if self.state["plan"] not in pack["eligible_plans"]:
            return _billing_v2_error("Your plan cannot add this add-on.")
        return Response({"result": {
            "addon": pack["key"],
            "display_name": pack["display_name"],
            "estimated_charge_today_usd": pack["monthly_usd"],
            "amount_due_cents": pack["monthly_usd"] * 100,
            "currency": "usd",
            "proration_date": int(time.time()),
            "recurring_usd": pack["monthly_usd"],
            "billing_interval": "monthly",
            "preview_source": "stripe",
        }})


class BillingV2AddonView(BillingV2FixtureView):
    """``add-addon/`` and ``remove-addon/`` for the Security Pack, charged to the card on file."""

    removing = False

    def post(self, request, *args, **kwargs):
        key = request.data.get("addon") or request.data.get("plan")
        pack = BILLING_V2_SECURITY_PACK
        if key != pack["key"]:
            return _billing_v2_error("Unknown add-on.")
        if not self.removing:
            if self.state["plan"] not in pack["eligible_plans"]:
                return _billing_v2_error("Your plan cannot add this add-on.")
            if self.state["card"] is None:
                return _billing_v2_error("Add a payment method first.", status=402)
            if request.data.get("agreed_amount_cents") != pack["monthly_usd"] * 100:
                return _billing_v2_error("The amount has changed.", status=409)
        self.state["security_pack"] = not self.removing
        action = "removed" if self.removing else "added"
        _billing_v2_record(self.state, f"addon_{action}", addon=key)
        self.save()
        return Response({"result": {
            "addon": key,
            "action": action,
            "plan": self.state["plan"],
            "security_pack_enabled": self.state["security_pack"],
        }})


@csrf_exempt
def billing_v2_checkout(request, session_id):
    """The test checkout page. GET shows what is being bought and the test card; POST pays and
    sends the browser to the app's return URL. Keyed by the session id the upgrade minted, as
    Stripe Checkout is: a top-level page carries no API token."""
    from django.core.cache import cache
    from django.http import HttpResponse, HttpResponseRedirect
    from django.utils.html import escape

    if request.headers.get("User-Agent") != CLOUD_BILLING_USER_AGENT:
        raise Http404
    key = BILLING_V2_CHECKOUT_KEY.format(session_id)
    checkout = cache.get(key)
    if not checkout or checkout["status"] != "open":
        raise Http404
    plan = _billing_v2_plan(checkout["plan"])
    if request.method == "POST":
        checkout.update(status="complete", card={"id": "pm_e2e_" + secrets.token_hex(8),
                                                 **BILLING_V2_TEST_CARD})
        cache.set(key, checkout, timeout=None)
        return HttpResponseRedirect(checkout["success_url"], status=303)
    if request.method != "GET":
        raise Http404
    price = plan["annual_usd"] if checkout["billing_interval"] == "annual" else plan["monthly_usd"]
    per = "year" if checkout["billing_interval"] == "annual" else "month"
    card = BILLING_V2_TEST_CARD
    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>Test checkout</title></head><body>
<main><h1>Test checkout</h1>
<p>Subscribe to {escape(plan['display_name'])}: ${price} per {per}</p>
<p>Pay with test card {escape(card['brand'].title())} ending in {escape(card['last4'])}</p>
<form method="post"><button type="submit">Pay and subscribe</button></form>
<p><a href="{escape(checkout['cancel_url'])}">Cancel and go back</a></p></main></body></html>"""
    return HttpResponse(page)
