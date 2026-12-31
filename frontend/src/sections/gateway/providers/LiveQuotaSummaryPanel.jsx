import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import Stack from "@mui/material/Stack";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";

import Iconify from "src/components/iconify";
import { GatewayStatusChip } from "../components/frame";
import { extractQuotaWindows, formatAbsoluteReset } from "../utils/resetWindow";
import { useLiveText } from "../utils/useLiveText";
import { providerLabelFor } from "./hooks/useConnectedAccountModels";
import LimitResetLine from "./LimitResetLine";
import QuotaWindowBar from "./QuotaWindowBar";
import {
  accountCapFacts,
  accountCountdowns,
  formatCooldown,
  upstreamRateFacts,
} from "./quotaFacts";

function planLabel(account) {
  const plan = account.quota?.plan_type || account.plan_type || "";
  return plan ? plan.charAt(0).toUpperCase() + plan.slice(1) : "";
}

function AccountLimits({ account }) {
  useLiveText(() => accountCountdowns(account));
  const quota = account.quota || {};
  const windows = extractQuotaWindows(quota);
  const facts = [...upstreamRateFacts(quota), ...accountCapFacts(account)];
  const plan = planLabel(account);
  const needsReauth =
    account.needs_reconnect || account.status === "reauth_required";
  const cooldown =
    account.status === "cooling"
      ? formatCooldown(quota.cooldown_until, quota.cooldown_reason) ||
        "Cooldown"
      : null;
  return (
    <Box
      data-testid={`live-quota-account-${account.id}`}
      sx={{
        p: 1.5,
        border: 1,
        borderColor: "divider",
        borderRadius: 1,
        minWidth: 0,
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={0.75}
        flexWrap="wrap"
        useFlexGap
      >
        <Typography typography="s1" fontWeight={600} noWrap>
          {account.label || "Connected account"}
        </Typography>
        <Typography typography="s3" color="text.secondary" noWrap>
          {providerLabelFor(account.provider)}
        </Typography>
        {plan && <Chip size="small" variant="outlined" label={plan} />}
        {needsReauth && (
          <GatewayStatusChip tone="error" label="Re-auth needed" />
        )}
        {cooldown && (
          <Tooltip title={formatAbsoluteReset(quota.cooldown_until) || ""}>
            <Box component="span" sx={{ display: "inline-flex" }}>
              <GatewayStatusChip tone="warning" label={cooldown} />
            </Box>
          </Tooltip>
        )}
      </Stack>
      <Stack spacing={0.75} sx={{ mt: 1 }}>
        {windows.map((item) => (
          <QuotaWindowBar
            key={item.id}
            window={item}
            testId={`live-quota-window-${account.id}-${item.id}`}
          />
        ))}
        {facts.map((fact) => (
          <Tooltip
            key={fact.id}
            title={formatAbsoluteReset(fact.resetsAt) || ""}
          >
            <Typography
              typography="s3"
              color="text.secondary"
              sx={{ fontVariantNumeric: "tabular-nums" }}
            >
              {fact.text}
            </Typography>
          </Tooltip>
        ))}
        {!windows.length && !facts.length && (
          <Typography typography="s3" color="text.secondary">
            {quota.total_requests > 0
              ? "No cap configured, and the provider reports no limits."
              : "Awaiting live usage"}
          </Typography>
        )}
        <LimitResetLine
          account={account}
          testId={`live-quota-resets-${account.id}`}
        />
      </Stack>
    </Box>
  );
}

AccountLimits.propTypes = { account: PropTypes.object.isRequired };

/** Each connected account's limits, what is left of them and when they reset. */
export default function LiveQuotaSummaryPanel({
  accounts,
  refreshing = false,
  onRefreshUsage,
}) {
  if (!accounts.length) return null;
  return (
    <Stack spacing={1} data-testid="live-quota-summary">
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        spacing={1}
      >
        <Typography component="h2" typography="m3">
          Live limits and resets
        </Typography>
        <Button
          size="small"
          variant="outlined"
          startIcon={<Iconify icon="solar:refresh-linear" width={14} />}
          disabled={refreshing}
          onClick={onRefreshUsage}
          data-testid="live-quota-refresh-btn"
        >
          {refreshing ? "Refreshing…" : "Refresh limits"}
        </Button>
      </Stack>
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: {
            xs: "1fr",
            md: "repeat(2, minmax(0, 1fr))",
          },
          gap: 1,
        }}
      >
        {accounts.map((account) => (
          <AccountLimits key={account.id} account={account} />
        ))}
      </Box>
    </Stack>
  );
}

LiveQuotaSummaryPanel.propTypes = {
  accounts: PropTypes.arrayOf(PropTypes.object).isRequired,
  refreshing: PropTypes.bool,
  onRefreshUsage: PropTypes.func.isRequired,
};
