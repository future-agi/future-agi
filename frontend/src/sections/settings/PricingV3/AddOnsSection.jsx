/**
 * Settings › Plans › Add-ons
 *
 * Two calm horizontal cards under the plan ladder: the Security Pack
 * (Business) and the Dedicated Warm Pool (Team & Business). Each card shows
 * whether the add-on is on, its price, and one action. Nothing is charged or
 * removed until the user confirms in a dialog.
 */

import React from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Chip,
  DialogContent,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CustomDialog from "src/sections/develop-detail/Common/CustomDialog/CustomDialog";

import { resolveCatalogAddons } from "./hostedSandboxPricing";
import {
  WARM_POOL_UNAVAILABLE_REASON,
  isAddonPurchaseEnabled,
  isWarmPoolAddonKey,
} from "./constants";

const TABULAR = { fontVariantNumeric: "tabular-nums" };
const DEFAULT_WARM_POOL_NAME = "Dedicated Warm Pool";

const PLAN_NAMES = {
  developer: "Developer",
  team: "Team",
  business: "Business",
  enterprise: "Enterprise",
};

// ── State helpers ───────────────────────────────

// "info": not offered on this plan · "available" · "active" · "included"
function securityPackStateFor(plan, active) {
  if (plan === "enterprise") return "included";
  if (plan === "business") return active ? "active" : "available";
  return "info";
}

function warmPoolStateFor(plan, pools, eligiblePlans) {
  if (plan === "enterprise") return "included";
  if (plan && eligiblePlans.includes(plan)) {
    return pools > 0 ? "active" : "available";
  }
  return "info";
}

// The warm pool is sold only when the billing API says reservations work
// (fails closed). An explicit prop wins; otherwise read the live catalog entry.
function warmPoolPurchaseEnabledFor(explicit, pricingV2) {
  if (typeof explicit === "boolean") return explicit;
  const addons = Array.isArray(pricingV2?.addons) ? pricingV2.addons : [];
  const live = addons.find((a) => isWarmPoolAddonKey(a?.key));
  return live ? isAddonPurchaseEnabled(live) : false;
}

/**
 * Resolves Pricing V2 add-on catalog metadata with truthful Dedicated Warm
 * Pool wording matching billing/pricing_v2.py (warm_pools / warm_pool_microvms;
 * elastic burst concurrency is included on Team & Business at $0 slot fee).
 */
function resolveAddonsForDisplay(pricingV2) {
  const { securityPack, burstPack } = resolveCatalogAddons(pricingV2);
  const addons = Array.isArray(pricingV2?.addons) ? pricingV2.addons : [];
  const liveWarmPool = addons.find((a) => a?.key === "sandbox_burst") || null;
  const liveName =
    typeof liveWarmPool?.display_name === "string"
      ? liveWarmPool.display_name.trim()
      : "";
  const warmPoolName =
    liveName && !/concurrent sandboxes/i.test(liveName)
      ? liveName
      : DEFAULT_WARM_POOL_NAME;

  return {
    securityPack,
    warmPool: {
      ...burstPack,
      name: warmPoolName,
      microVmsPerPool: burstPack.sandboxesPerPack,
    },
  };
}

// ── One add-on card ────────────────────────────────────────────────────────

function AddOnCard({
  testId,
  icon,
  name,
  description,
  priceLabel,
  state,
  activeLabel,
  statusText,
  addLabel,
  removeLabel,
  canAddMore,
  purchaseEnabled = true,
  onAdd,
  onRemove,
}) {
  const active = state === "active";
  const showAdd =
    purchaseEnabled && (state === "available" || (active && canAddMore));
  return (
    <Box
      data-testid={testId}
      data-state={state}
      sx={{
        p: 2,
        borderRadius: "12px",
        border: "1px solid",
        borderColor: active ? "primary.main" : "divider",
        bgcolor: active ? "action.selected" : "background.paper",
        display: "flex",
        alignItems: "center",
        gap: 2,
        flexWrap: { xs: "wrap", sm: "nowrap" },
        minWidth: 0,
      }}
    >
      <Box
        sx={{
          width: 36,
          height: 36,
          borderRadius: "10px",
          border: "1px solid",
          borderColor: "divider",
          display: "grid",
          placeItems: "center",
          flexShrink: 0,
        }}
      >
        <Iconify icon={icon} width={18} sx={{ color: "text.secondary" }} />
      </Box>

      <Box sx={{ minWidth: 0, flex: "1 1 200px" }}>
        <Stack
          direction="row"
          alignItems="center"
          spacing={0.75}
          flexWrap="wrap"
          useFlexGap
        >
          <Typography variant="subtitle2" fontWeight={600}>
            {name}
          </Typography>
          {active && (
            <Chip
              label={activeLabel}
              size="small"
              color="success"
              variant="outlined"
            />
          )}
        </Stack>
        <Typography variant="body2" color="text.secondary" sx={TABULAR}>
          {description}
        </Typography>
        <Typography
          variant="caption"
          color="text.secondary"
          display="block"
          sx={TABULAR}
        >
          {statusText}
        </Typography>
      </Box>

      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{ flexShrink: 0, ml: "auto" }}
      >
        <Typography
          variant="body2"
          fontWeight={600}
          sx={{ ...TABULAR, mr: 0.5, whiteSpace: "nowrap" }}
        >
          {priceLabel}
        </Typography>
        {active && (
          <Button
            size="small"
            color="error"
            variant="text"
            aria-label={removeLabel}
            onClick={onRemove}
            sx={{ minWidth: 0 }}
          >
            Remove
          </Button>
        )}
        {showAdd && (
          <Button
            size="small"
            variant="outlined"
            aria-label={addLabel}
            onClick={onAdd}
          >
            {active ? "Add another" : "Add"}
          </Button>
        )}
        {!purchaseEnabled && state === "available" && (
          <Button size="small" variant="outlined" disabled>
            Unavailable
          </Button>
        )}
      </Stack>
    </Box>
  );
}

AddOnCard.propTypes = {
  testId: PropTypes.string.isRequired,
  icon: PropTypes.string.isRequired,
  name: PropTypes.string.isRequired,
  description: PropTypes.string.isRequired,
  priceLabel: PropTypes.string.isRequired,
  state: PropTypes.oneOf(["info", "available", "active", "included"])
    .isRequired,
  activeLabel: PropTypes.string,
  statusText: PropTypes.string.isRequired,
  addLabel: PropTypes.string.isRequired,
  removeLabel: PropTypes.string.isRequired,
  canAddMore: PropTypes.bool,
  purchaseEnabled: PropTypes.bool,
  onAdd: PropTypes.func,
  onRemove: PropTypes.func,
};

// ── Section ────────────────────────────────────────────────────────────────

export default function AddOnsSection({
  plan,
  securityPackActive,
  warmPools,
  burstPacks = 0,
  pricingV2,
  warmPoolPurchaseEnabled,
  onRequest,
}) {
  const { securityPack, warmPool } = resolveAddonsForDisplay(pricingV2);
  const poolCount = warmPools ?? burstPacks ?? 0;
  const warmPoolPurchasable = warmPoolPurchaseEnabledFor(
    warmPoolPurchaseEnabled,
    pricingV2,
  );
  const securityState = securityPackStateFor(plan, securityPackActive);
  const warmPoolState = warmPoolStateFor(
    plan,
    poolCount,
    warmPool.eligiblePlans,
  );
  const warmPoolMicroVms = poolCount * warmPool.microVmsPerPool;

  let securityStatus = null;
  if (securityState === "included") securityStatus = "Included on Enterprise";
  else if (securityState === "info") securityStatus = "Business add-on";

  let warmPoolStatus = null;
  if (warmPoolState === "included")
    warmPoolStatus = "Custom capacity on Enterprise";
  else if (warmPoolState === "info") warmPoolStatus = "Team & Business add-on";
  else if (warmPoolState === "available" && !warmPoolPurchasable)
    warmPoolStatus = WARM_POOL_UNAVAILABLE_REASON;
  else if (warmPoolState === "active")
    warmPoolStatus = `${poolCount} ${poolCount === 1 ? "pool" : "pools"} · ${warmPoolMicroVms} warm-pool isolated containers · $${(
      poolCount * warmPool.monthlyFeeUsd
    ).toLocaleString("en-US")}/mo`;

  return (
    <Box component="section" aria-labelledby="plans-addons-heading">
      <Typography
        id="plans-addons-heading"
        component="h2"
        variant="subtitle2"
        fontWeight={600}
      >
        Add-ons
      </Typography>
      <Typography variant="body2" color="text.secondary" mb={1.5}>
        Billed monthly on top of your plan. Change them any time.
      </Typography>
      <Box
        data-testid="plans-addons"
        sx={{
          display: "grid",
          gridTemplateColumns: {
            xs: "minmax(0, 1fr)",
            md: "repeat(2, minmax(0, 1fr))",
          },
          gap: 2,
        }}
      >
        <AddOnCard
          testId="security-pack-card"
          icon="solar:shield-check-linear"
          name={securityPack.name}
          description={
            securityPack.includesIpAllowlist
              ? "SAML SSO, HIPAA BAA, custom roles, PII masking, IP allow-listing, audit-log export"
              : "SAML SSO, HIPAA BAA, custom roles, PII masking, audit-log export"
          }
          priceLabel={securityPack.priceLabel}
          state={securityState}
          activeLabel="Active"
          statusText={securityStatus || "Business"}
          addLabel="Add Security Pack"
          removeLabel="Remove Security Pack"
          onAdd={() => onRequest({ addon: "security_pack", action: "add" })}
          onRemove={() =>
            onRequest({ addon: "security_pack", action: "remove" })
          }
        />
        <AddOnCard
          testId="burst-pack-card"
          icon="solar:layers-linear"
          name={warmPool.name}
          description={`Reserves ${warmPool.microVmsPerPool} warm-pool isolated containers per pack · elastic burst concurrency is included on your plan ($0 slot fee)`}
          priceLabel={warmPool.priceLabel}
          state={warmPoolState}
          activeLabel={poolCount > 1 ? `Active × ${poolCount}` : "Active"}
          statusText={
            warmPoolStatus ||
            `Team & Business · stackable up to ${warmPool.maxPacks} packs`
          }
          addLabel={`Add ${warmPool.name}`}
          removeLabel={`Remove ${warmPool.name}`}
          canAddMore={poolCount < warmPool.maxPacks}
          purchaseEnabled={warmPoolPurchasable}
          onAdd={() =>
            onRequest({ addon: "concurrency_burst_pack", action: "add" })
          }
          onRemove={() =>
            onRequest({ addon: "concurrency_burst_pack", action: "remove" })
          }
        />
      </Box>
    </Box>
  );
}

AddOnsSection.propTypes = {
  plan: PropTypes.string,
  securityPackActive: PropTypes.bool,
  warmPools: PropTypes.number,
  burstPacks: PropTypes.number,
  pricingV2: PropTypes.object,
  warmPoolPurchaseEnabled: PropTypes.bool,
  onRequest: PropTypes.func.isRequired,
};

// ── Confirmation dialog ────────────────────────────────────────────────────

const usd = (n) =>
  `$${Number(n).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

export function AddOnDialog({
  request,
  plan,
  warmPools,
  burstPacks = 0,
  pricingV2,
  loading,
  onClose,
  onConfirm,
}) {
  const { securityPack, warmPool } = resolveAddonsForDisplay(pricingV2);
  const open = Boolean(request);
  const isSecurity = request?.addon === "security_pack";
  const adding = request?.action === "add";
  const planName = PLAN_NAMES[plan] || "current";
  const poolCount = warmPools ?? burstPacks ?? 0;

  let title = "";
  let action = "";
  let body = "";
  if (isSecurity && adding) {
    title = `Add Security Pack (${usd(securityPack.monthlyFeeUsd).replace(".00", "")}/mo)`;
    action = `Add for ${usd(securityPack.monthlyFeeUsd)}/mo`;
    const ipAllowlistAdd = securityPack.includesIpAllowlist
      ? ", IP allow-listing"
      : "";
    body = `Adds SAML single sign-on, a HIPAA BAA, custom roles, PII masking${ipAllowlistAdd} and audit-log export to your Business plan. ${usd(securityPack.monthlyFeeUsd)}/mo is added to your next invoice.`;
  } else if (isSecurity) {
    title = "Remove Security Pack?";
    action = "Remove";
    const ipAllowlistRemove = securityPack.includesIpAllowlist
      ? "IP allow-listing, "
      : "";
    body = `SAML SSO, the HIPAA BAA, custom roles, PII masking, ${ipAllowlistRemove}and audit-log export turn off immediately. Unused time is prorated on your next invoice.`;
  } else if (adding) {
    const next = poolCount + 1;
    title = `Add ${warmPool.name} (${usd(warmPool.monthlyFeeUsd).replace(".00", "")}/mo)`;
    action = `Add for ${usd(warmPool.monthlyFeeUsd)}/mo`;
    body = `Reserves ${warmPool.microVmsPerPool} warm-pool isolated containers on your ${planName} plan (elastic burst concurrency is already included at $0 slot fee). You'll have ${next} ${next === 1 ? "pool" : "pools"} (${next * warmPool.microVmsPerPool} warm-pool isolated containers), ${usd(next * warmPool.monthlyFeeUsd)}/mo on your next invoice.`;
  } else {
    const next = Math.max(0, poolCount - 1);
    title = `Remove ${warmPool.name}?`;
    action = "Remove";
    body = `Your dedicated warm pool drops by ${warmPool.microVmsPerPool} isolated containers now (elastic burst concurrency remains included at $0 slot fee). ${
      next > 0
        ? `You'll keep ${next} ${next === 1 ? "pool" : "pools"} (${next * warmPool.microVmsPerPool} warm-pool isolated containers, ${usd(next * warmPool.monthlyFeeUsd)}/mo).`
        : "No Dedicated Warm Pools will be on your next invoice."
    }`;
  }

  return (
    <CustomDialog
      open={open}
      onClose={onClose}
      title={title}
      actionButton={action}
      color={adding ? "primary" : "error"}
      onClickAction={onConfirm}
      loading={loading}
      preTitleIcon={
        isSecurity ? "solar:shield-check-linear" : "solar:layers-linear"
      }
    >
      <DialogContent sx={{ px: 0 }} data-testid="addon-dialog">
        <Typography variant="body2" color="text.secondary">
          {body}
        </Typography>
      </DialogContent>
    </CustomDialog>
  );
}

AddOnDialog.propTypes = {
  request: PropTypes.shape({
    addon: PropTypes.oneOf([
      "security_pack",
      "concurrency_burst_pack",
      "dedicated_warm_pool",
      "warm_pools",
    ]),
    action: PropTypes.oneOf(["add", "remove"]),
  }),
  plan: PropTypes.string,
  warmPools: PropTypes.number,
  burstPacks: PropTypes.number,
  pricingV2: PropTypes.object,
  loading: PropTypes.bool,
  onClose: PropTypes.func.isRequired,
  onConfirm: PropTypes.func.isRequired,
};
