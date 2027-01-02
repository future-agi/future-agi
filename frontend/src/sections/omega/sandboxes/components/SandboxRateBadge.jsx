import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";

import {
  COMPETITOR_SANDBOX_RATES,
  SANDBOX_COMPUTE_TIERS,
  sandboxRateText,
  compareSandboxRates,
  formatUsd,
  hourlyComputeUsd,
} from "../lib/pricing";

const tabular = { fontVariantNumeric: "tabular-nums" };

function StatusPill({ tone = "neutral", children, testId }) {
  return (
    <Box
      component="span"
      data-testid={testId}
      sx={(theme) => {
        const s = theme.palette.status?.[tone] ?? theme.palette.status?.neutral;
        return {
          display: "inline-flex",
          alignItems: "center",
          px: 1,
          py: 0.25,
          borderRadius: 0.75,
          border: "1px solid",
          borderColor: s?.border ?? "divider",
          bgcolor: s?.bg ?? "background.neutral",
          color: s?.fg ?? "text.secondary",
          typography: "s3",
          fontWeight: "fontWeightMedium",
          whiteSpace: "nowrap",
          ...tabular,
        };
      }}
    >
      {children}
    </Box>
  );
}

StatusPill.propTypes = {
  tone: PropTypes.oneOf(["success", "info", "warning", "danger", "neutral"]),
  children: PropTypes.node.isRequired,
  testId: PropTypes.string,
};

/**
 * Transparent per-second rate & competitor savings panel built strictly on
 * Future AGI Design System surface and status tokens (light + dark parity).
 */
export default function SandboxRateBadge({
  variant = "create",
  cpus = 0.5,
  memoryMb = 1024,
  sandboxes = [],
}) {
  if (variant === "fleet") {
    const active = sandboxes.filter(
      (item) => item.state === "active" && !item.pausedAt,
    );
    const hibernated = sandboxes.filter((item) => item.state === "hibernated");
    const fleetHourly = active.reduce(
      (sum, item) =>
        sum +
        hourlyComputeUsd(
          item.limits?.cpus ?? 0,
          item.limits?.memoryMb ?? 0,
          item.computeTier,
        ),
      0,
    );
    const refCompare = compareSandboxRates(2, 4096);

    return (
      <Box
        data-testid="sandboxes-fleet-pricing"
        sx={{
          mb: 2,
          px: 2,
          py: 1.5,
          borderRadius: 1,
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.neutral",
          display: "flex",
          flexWrap: "wrap",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 1.5,
        }}
      >
        <Box
          sx={{
            display: "flex",
            flexDirection: "column",
            gap: 0.5,
            minWidth: 0,
          }}
        >
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              gap: 1,
              flexWrap: "wrap",
            }}
          >
            <Typography
              typography="s1"
              fontWeight="fontWeightSemiBold"
              color="text.primary"
            >
              Transparent per-second compute
            </Typography>
            {Object.values(SANDBOX_COMPUTE_TIERS).map((tier) => (
              <StatusPill key={tier.id} tone="neutral">
                {tier.label}: {sandboxRateText(tier)}
              </StatusPill>
            ))}
            <StatusPill tone="success">
              No charge if our system fails
            </StatusPill>
          </Box>
          <Typography typography="s3" color="text.secondary" sx={tabular}>
            Standard (2 vCPU / 4 GiB): Save {refCompare.savingsVsModalPct}% vs Modal ($
            {COMPETITOR_SANDBOX_RATES.modal.cpuUsdPerVcpuHour}/$
            {COMPETITOR_SANDBOX_RATES.modal.ramUsdPerGibHour}) and{" "}
            {refCompare.savingsVsE2bDaytonaPct}% vs E2B &amp; Daytona ($
            {COMPETITOR_SANDBOX_RATES.e2bDaytona.cpuUsdPerVcpuHour}/$
            {COMPETITOR_SANDBOX_RATES.e2bDaytona.ramUsdPerGibHour}) · 5 GiB
            storage &amp; 1 GB egress free monthly
          </Typography>
        </Box>
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 2.5,
            flexWrap: "wrap",
          }}
        >
          <Box sx={{ textAlign: { xs: "left", sm: "right" } }}>
            <Typography typography="s3" color="text.secondary">
              Active fleet burn
            </Typography>
            <Typography
              typography="s1"
              fontWeight="fontWeightSemiBold"
              color="text.primary"
              data-testid="fleet-hourly-rate"
              sx={tabular}
            >
              {formatUsd(fleetHourly, { decimals: 4 })}/hr
            </Typography>
          </Box>
          <Box sx={{ textAlign: { xs: "left", sm: "right" } }}>
            <Typography typography="s3" color="text.secondary">
              Hibernated compute
            </Typography>
            <Typography
              typography="s1"
              fontWeight="fontWeightMedium"
              sx={(theme) => ({
                color: theme.palette.status?.success?.fg ?? "success.main",
                ...tabular,
              })}
            >
              $0.000/hr ({hibernated.length})
            </Typography>
          </Box>
        </Box>
      </Box>
    );
  }

  const cmp = compareSandboxRates(cpus, memoryMb);
  const memGib = Number.isFinite(Number(memoryMb))
    ? Number(memoryMb) / 1024
    : 0;
  const memText = Number.isInteger(memGib)
    ? `${memGib} GiB`
    : `${Math.round(memGib * 100) / 100} GiB`;

  return (
    <Box
      data-testid="create-rate-badge"
      sx={{
        px: 1.5,
        py: 1.25,
        borderRadius: 1,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.neutral",
        display: "flex",
        flexDirection: "column",
        gap: 0.75,
      }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          flexWrap: "wrap",
          gap: 1,
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1,
            flexWrap: "wrap",
          }}
        >
          <Typography
            typography="s1"
            fontWeight="fontWeightSemiBold"
            color="text.primary"
            data-testid="create-rate-hourly"
            sx={tabular}
          >
            Standard: {formatUsd(cmp.omegaHourly, { decimals: 4 })}/hr
          </Typography>
          <Typography typography="s3" color="text.secondary" sx={tabular}>
            {cpus} vCPU · {memText} ·{" "}
            {sandboxRateText(SANDBOX_COMPUTE_TIERS.standard)}
          </Typography>
        </Box>
        <StatusPill tone="success">No charge if our system fails</StatusPill>
      </Box>
      <Box
        sx={{
          display: "flex",
          flexWrap: "wrap",
          gap: 1.5,
          alignItems: "center",
        }}
      >
        <Typography
          typography="s3"
          fontWeight="fontWeightMedium"
          data-testid="create-rate-savings"
          sx={(theme) => ({
            color: theme.palette.status?.success?.fg ?? "success.main",
            ...tabular,
          })}
        >
          Save {cmp.savingsVsModalPct}% vs Modal (
          {formatUsd(cmp.modalHourly, { decimals: 4 })}/hr)
        </Typography>
        <Typography typography="s3" color="text.secondary" sx={tabular}>
          Save {cmp.savingsVsE2bDaytonaPct}% vs E2B / Daytona (
          {formatUsd(cmp.e2bDaytonaHourly, { decimals: 4 })}/hr)
        </Typography>
      </Box>
      <Typography typography="s3" color="text.secondary" sx={tabular}>
        Performance:{" "}
        {formatUsd(hourlyComputeUsd(cpus, memoryMb, "performance"), {
          decimals: 4,
        })}
        /hr · {sandboxRateText(SANDBOX_COMPUTE_TIERS.performance)}
      </Typography>
    </Box>
  );
}

SandboxRateBadge.propTypes = {
  variant: PropTypes.oneOf(["create", "fleet"]),
  cpus: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  memoryMb: PropTypes.oneOfType([PropTypes.number, PropTypes.string]),
  sandboxes: PropTypes.arrayOf(PropTypes.object),
};
