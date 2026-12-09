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
  alpha,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CustomDialog from "src/sections/develop-detail/Common/CustomDialog/CustomDialog";

import { SECURITY_PACK_ADDON, WARM_POOL_ADDON } from "./hostedSandboxPricing";

const TABULAR = { fontVariantNumeric: "tabular-nums" };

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

function warmPoolStateFor(plan, pools) {
  if (plan === "enterprise") return "included";
  if (WARM_POOL_ADDON.eligiblePlans.includes(plan)) {
    return pools > 0 ? "active" : "available";
  }
  return "info";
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
  onAdd,
  onRemove,
}) {
  const active = state === "active";
  return (
    <Box
      data-testid={testId}
      data-state={state}
      sx={{
        p: 2,
        borderRadius: "12px",
        border: "1px solid",
        borderColor: active ? "primary.main" : "divider",
        bgcolor: (theme) =>
          active
            ? alpha(
                theme.palette.primary.main,
                theme.palette.mode === "dark" ? 0.08 : 0.03,
              )
            : "background.paper",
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
        {(state === "available" || (active && canAddMore)) && (
          <Button
            size="small"
            variant="outlined"
            aria-label={addLabel}
            onClick={onAdd}
          >
            {active ? "Add another" : "Add"}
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
  onAdd: PropTypes.func,
  onRemove: PropTypes.func,
};

// ── Section ────────────────────────────────────────────────────────────────

export default function AddOnsSection({
  plan,
  securityPackActive,
  warmPools,
  burstPacks = 0,
  onRequest,
}) {
  const poolCount = warmPools ?? burstPacks ?? 0;
  const securityState = securityPackStateFor(plan, securityPackActive);
  const warmPoolState = warmPoolStateFor(plan, poolCount);
  const warmMicroVms = poolCount * WARM_POOL_ADDON.warmMicroVmsPerPool;

  let securityStatus = null;
  if (securityState === "included") securityStatus = "Included on Enterprise";
  else if (securityState === "info") securityStatus = "Business add-on";

  let warmPoolStatus = null;
  if (warmPoolState === "included")
    warmPoolStatus = "Custom capacity on Enterprise";
  else if (warmPoolState === "info") warmPoolStatus = "Team & Business add-on";
  else if (warmPoolState === "active")
    warmPoolStatus = `${poolCount} ${poolCount === 1 ? "pool" : "pools"} · ${warmMicroVms} always-warm <100ms microVMs · $${(
      poolCount * WARM_POOL_ADDON.monthlyFeeUsd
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
          name={SECURITY_PACK_ADDON.name}
          description="SAML SSO, SCIM, HIPAA BAA, custom roles, PII masking, audit-log export"
          priceLabel={SECURITY_PACK_ADDON.priceLabel}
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
          name={WARM_POOL_ADDON.name}
          description={`${WARM_POOL_ADDON.warmMicroVmsPerPool} always-warm <${WARM_POOL_ADDON.coldStartSlaMs}ms microVMs · pinned regional capacity`}
          priceLabel={WARM_POOL_ADDON.priceLabel}
          state={warmPoolState}
          activeLabel={poolCount > 1 ? `Active × ${poolCount}` : "Active"}
          statusText={
            warmPoolStatus ||
            "Team & Business · standard burst concurrency included free"
          }
          addLabel="Add Dedicated Warm Pool"
          removeLabel="Remove Dedicated Warm Pool"
          canAddMore={poolCount < WARM_POOL_ADDON.maxPacks}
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
  loading,
  onClose,
  onConfirm,
}) {
  const open = Boolean(request);
  const isSecurity = request?.addon === "security_pack";
  const adding = request?.action === "add";
  const planName = PLAN_NAMES[plan] || "current";
  const poolCount = warmPools ?? burstPacks ?? 0;

  let title = "";
  let action = "";
  let body = "";
  if (isSecurity && adding) {
    title = `Add Security Pack (${usd(SECURITY_PACK_ADDON.monthlyFeeUsd).replace(".00", "")}/mo)`;
    action = `Add for ${usd(SECURITY_PACK_ADDON.monthlyFeeUsd)}/mo`;
    body = `Adds SAML single sign-on, SCIM, a HIPAA BAA, custom roles, PII masking, IP allow-listing and audit-log export to your Business plan. ${usd(SECURITY_PACK_ADDON.monthlyFeeUsd)}/mo is added to your next invoice.`;
  } else if (isSecurity) {
    title = "Remove Security Pack?";
    action = "Remove";
    body =
      "SSO, SCIM, the HIPAA BAA and the other Security Pack controls turn off now, and the pack is no longer on your next invoice.";
  } else if (adding) {
    const next = poolCount + 1;
    title = `Add a Dedicated Warm Pool (${usd(WARM_POOL_ADDON.monthlyFeeUsd).replace(".00", "")}/mo)`;
    action = `Add for ${usd(WARM_POOL_ADDON.monthlyFeeUsd)}/mo`;
    body = `Reserves ${WARM_POOL_ADDON.warmMicroVmsPerPool} always-warm <${WARM_POOL_ADDON.coldStartSlaMs}ms microVMs with pinned regional capacity on your ${planName} plan (standard burst concurrency is already included free). You'll have ${next} ${next === 1 ? "pool" : "pools"} (${next * WARM_POOL_ADDON.warmMicroVmsPerPool} warm microVMs), ${usd(next * WARM_POOL_ADDON.monthlyFeeUsd)}/mo on your next invoice.`;
  } else {
    const next = Math.max(0, poolCount - 1);
    title = "Remove a Dedicated Warm Pool?";
    action = "Remove";
    body = `Your reserved warm pool drops by ${WARM_POOL_ADDON.warmMicroVmsPerPool} always-warm microVMs now (standard burst concurrency remains included free). ${
      next > 0
        ? `You'll keep ${next} ${next === 1 ? "pool" : "pools"} (${usd(next * WARM_POOL_ADDON.monthlyFeeUsd)}/mo).`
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
      "warm_pools",
    ]),
    action: PropTypes.oneOf(["add", "remove"]),
  }),
  plan: PropTypes.string,
  warmPools: PropTypes.number,
  burstPacks: PropTypes.number,
  loading: PropTypes.bool,
  onClose: PropTypes.func.isRequired,
  onConfirm: PropTypes.func.isRequired,
};
