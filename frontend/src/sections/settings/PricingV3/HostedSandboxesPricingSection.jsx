import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Chip,
  Divider,
  Stack,
  Tab,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Tabs,
  Typography,
} from "@mui/material";
import Section from "src/components/section";

import {
  CONCURRENCY_LADDER,
  DEPLOYMENT_AND_STATE_RATES,
  GATEWAY_RATE_ROWS,
  formatComputeRate,
  SANDBOX_DATA_DIMENSIONS,
  SANDBOX_COMPUTE_TIERS,
  sandboxComputeDimensions,
  HOSTED_SANDBOX_EXTRA_DIMENSIONS,
  HOSTED_SANDBOX_RATES,
  MCP_RATE_ROWS,
  MEMORY_COMPETITOR_COLUMNS,
  MEMORY_COMPETITOR_GRID,
  MEMORY_RATE_ROWS,
  OBSERVE_RATE_ROWS,
  RATE_CARD_TABS,
  resolveCatalogPlans,
  SANDBOX_GPU_TIERS,
} from "./hostedSandboxPricing";
import { COMPUTE_DIMENSIONS } from "./sandboxCompute";

const TABULAR = { fontVariantNumeric: "tabular-nums" };

const TABLE_WRAPPER_SX = {
  overflowX: "auto",
  border: "1px solid",
  borderColor: "divider",
  borderRadius: "10px",
  "& td, & th": { borderBottomStyle: "solid" },
  "& tbody tr:last-child td": { borderBottom: 0 },
};

function RateTable({ rows, ariaLabel, nameHeader = "Meter" }) {
  return (
    <TableContainer sx={TABLE_WRAPPER_SX}>
      <Table size="small" aria-label={ariaLabel} sx={{ minWidth: 520 }}>
        <TableHead>
          <TableRow>
            <TableCell sx={{ width: "34%" }}>{nameHeader}</TableCell>
            <TableCell sx={{ width: "26%" }}>Rate</TableCell>
            <TableCell>Included &amp; rules</TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {rows.map((row) => (
            <TableRow key={row.label} hover>
              <TableCell sx={{ fontWeight: 500 }}>{row.label}</TableCell>
              <TableCell sx={{ fontWeight: 600, ...TABULAR }}>
                {row.rate}
              </TableCell>
              <TableCell>
                <Typography variant="body2" color="text.secondary">
                  {row.note}
                </Typography>
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </TableContainer>
  );
}

RateTable.propTypes = {
  rows: PropTypes.arrayOf(
    PropTypes.shape({
      label: PropTypes.string.isRequired,
      rate: PropTypes.string.isRequired,
      note: PropTypes.string.isRequired,
    }),
  ).isRequired,
  ariaLabel: PropTypes.string.isRequired,
  nameHeader: PropTypes.string,
};

function firstPaidPrice(pricing, dimKey, fallback) {
  const tiers = pricing?.[dimKey]?.tiers;
  if (!Array.isArray(tiers)) return fallback;
  const paid = tiers.find((t) => Number(t?.price_per_unit || 0) > 0);
  const price = Number(paid?.price_per_unit);
  return Number.isFinite(price) && price > 0 ? price : fallback;
}

function formatUsdRate(value, minDecimals = 3) {
  const num = Number(value);
  if (!Number.isFinite(num)) return "$0.00";
  const str = num.toFixed(Math.max(minDecimals, 2));
  return `$${str.replace(/(\.\d{2,}?)0+$/, "$1")}`;
}

function resolveCatalogConcurrencyLadder(pricingV2) {
  if (!Array.isArray(pricingV2?.plans) || pricingV2.plans.length === 0) {
    return CONCURRENCY_LADDER;
  }
  const { plansByKey } = resolveCatalogPlans(pricingV2);
  return CONCURRENCY_LADDER.map((tier) => {
    const plan = plansByKey[tier.key];
    if (!plan) return tier;
    const concurrent =
      plan.maxConcurrentSandboxes < 0
        ? "Unlimited"
        : plan.burstConcurrentSandboxes > plan.maxConcurrentSandboxes
          ? `${plan.maxConcurrentSandboxes.toLocaleString("en-US")} (burst ${plan.burstConcurrentSandboxes.toLocaleString("en-US")})`
          : plan.maxConcurrentSandboxes.toLocaleString("en-US");
    const session =
      plan.maxSessionHours < 0 ? "Custom" : `${plan.maxSessionHours}h`;
    return { ...tier, concurrent, session };
  });
}

function SandboxesAndGpusTab({ pricing, pricingV2 }) {
  const tiers = Object.values(SANDBOX_COMPUTE_TIERS).map((tier) => {
    const [cpuKey, ramKey] = COMPUTE_DIMENSIONS[`sandbox_${tier.id}`];
    const cpu = firstPaidPrice(pricing, cpuKey, tier.cpuUsdPerVcpuHour);
    const ram = firstPaidPrice(pricing, ramKey, tier.ramUsdPerGibHour);
    return {
      ...tier,
      cpuUsdPerVcpuHour: cpu,
      ramUsdPerGibHour: ram,
      cpuUsdPerVcpuSecond: cpu / 3600,
      ramUsdPerGibSecond: ram / 3600,
      referenceContainerHourUsd:
        cpu * HOSTED_SANDBOX_RATES.referenceContainerVcpus +
        ram * HOSTED_SANDBOX_RATES.referenceContainerRamGib,
    };
  });
  const deploymentCpu = firstPaidPrice(
    pricing,
    "deployment_vcpu_hours",
    DEPLOYMENT_AND_STATE_RATES.deploymentCpuUsdPerVcpuHour,
  );
  const deploymentRam = firstPaidPrice(
    pricing,
    "deployment_ram_gib_hours",
    DEPLOYMENT_AND_STATE_RATES.deploymentRamUsdPerGibHour,
  );
  const egressGb = firstPaidPrice(
    pricing,
    "sandbox_egress_gb",
    HOSTED_SANDBOX_RATES.egressUsdPerGb,
  );
  const allSandboxDimensions = [
    ...sandboxComputeDimensions(tiers),
    ...SANDBOX_DATA_DIMENSIONS.map((dim) => {
      if (dim.key === "egress") {
        return {
          ...dim,
          rateDisplay: `${formatUsdRate(egressGb, 2)} / GB (${formatUsdRate(HOSTED_SANDBOX_RATES.egressPremiumUsdPerGb, 2)} premium)`,
        };
      }
      return dim;
    }),
    ...HOSTED_SANDBOX_EXTRA_DIMENSIONS,
  ];
  const concurrencyLadder = resolveCatalogConcurrencyLadder(pricingV2);

  return (
    <Stack spacing={2.5} data-testid="rate-tab-panel-sandboxes">
      {/* Formula & Active-Only Strip */}
      <Stack
        direction={{ xs: "column", md: "row" }}
        spacing={1.5}
        justifyContent="space-between"
        alignItems={{ xs: "flex-start", md: "center" }}
        sx={{
          p: 1.75,
          borderRadius: "10px",
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "action.selected",
        }}
      >
        <Box>
          {tiers.map((tier) => (
            <Typography
              key={tier.id}
              variant="subtitle2"
              fontWeight={600}
              sx={TABULAR}
            >
              {tier.label}: ${formatComputeRate(tier.cpuUsdPerVcpuHour)} / vCPU-hr +{" "}
              ${formatComputeRate(tier.ramUsdPerGibHour)} / GiB-hr ={" "}
              ${formatComputeRate(tier.referenceContainerHourUsd)} / hr (
              {HOSTED_SANDBOX_RATES.referenceContainerVcpus} vCPU ·{" "}
              {HOSTED_SANDBOX_RATES.referenceContainerRamGib} GiB)
            </Typography>
          ))}
          <Typography variant="body2" sx={TABULAR}>
            Deployments: {formatUsdRate(deploymentCpu, 4)}/vCPU-hr +{" "}
            {formatUsdRate(deploymentRam, 4)}/GiB-hr
          </Typography>
          <Typography variant="caption" color="text.secondary">
            Billed strictly per active second. Paused, hibernated, and
            approval-wait time is $0.00.
          </Typography>
        </Box>
      </Stack>

      {/* Concurrency & Max-Session Ladder */}
      <Box>
        <Typography variant="subtitle2" fontWeight={600} mb={1}>
          Concurrency &amp; max session ladder
        </Typography>
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: {
              xs: "repeat(2, minmax(0, 1fr))",
              md: "repeat(4, minmax(0, 1fr))",
            },
            gap: 1.25,
          }}
        >
          {concurrencyLadder.map((tier) => (
            <Box
              key={tier.key}
              sx={{
                p: 1.5,
                borderRadius: "10px",
                border: "1px solid",
                borderColor: "divider",
                bgcolor: "background.paper",
              }}
            >
              <Typography
                variant="caption"
                color="text.secondary"
                fontWeight={600}
              >
                {tier.name}
              </Typography>
              <Typography variant="subtitle1" fontWeight={600} sx={TABULAR}>
                {tier.concurrent} concurrent
              </Typography>
              <Typography variant="body2" fontWeight={500} sx={TABULAR}>
                {tier.session} max session
              </Typography>
              <Typography
                variant="caption"
                color="text.secondary"
                display="block"
                mt={0.25}
              >
                {tier.note}
              </Typography>
            </Box>
          ))}
        </Box>
      </Box>

      {/* Active Compute, Storage & Snapshots */}
      <Box>
        <Typography variant="subtitle2" fontWeight={600} mb={1}>
          Compute, storage &amp; egress
        </Typography>
        <TableContainer sx={TABLE_WRAPPER_SX}>
          <Table
            size="small"
            aria-label="Active-only sandbox and storage rates"
            sx={{ minWidth: 520 }}
          >
            <TableHead>
              <TableRow>
                <TableCell sx={{ width: "32%" }}>Resource</TableCell>
                <TableCell sx={{ width: "28%" }}>Active rate</TableCell>
                <TableCell>Free allowance &amp; billing rule</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {allSandboxDimensions.map((dim) => (
                <TableRow key={dim.key} hover>
                  <TableCell sx={{ fontWeight: 500 }}>{dim.label}</TableCell>
                  <TableCell sx={TABULAR}>
                    <Typography variant="body2" fontWeight={600}>
                      {dim.rateDisplay}
                    </Typography>
                    {dim.perSecondDisplay && (
                      <Typography variant="caption" color="text.secondary">
                        {dim.perSecondDisplay}
                      </Typography>
                    )}
                  </TableCell>
                  <TableCell>
                    <Typography variant="body2" color="text.secondary">
                      {dim.allowanceDisplay}
                    </Typography>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </TableContainer>
      </Box>

      {/* 9 On-Demand GPU Tiers */}
      <Box>
        <Stack
          direction={{ xs: "column", sm: "row" }}
          justifyContent="space-between"
          alignItems={{ xs: "flex-start", sm: "baseline" }}
          spacing={0.5}
          mb={1}
        >
          <Typography variant="subtitle2" fontWeight={600}>
            On-demand GPUs (9 tiers · T4 to B200)
          </Typography>
          <Typography variant="caption" color="text.secondary">
            All plans (1 / 8 / 32 / Custom GPUs) · billed per active second ·
            $0.00 paused · 7–19% below Modal
          </Typography>
        </Stack>
        <TableContainer sx={TABLE_WRAPPER_SX}>
          <Table
            size="small"
            aria-label="On-demand GPU rates"
            sx={{ minWidth: 540 }}
          >
            <TableHead>
              <TableRow>
                <TableCell>GPU tier</TableCell>
                <TableCell align="right">VRAM</TableCell>
                <TableCell align="right">Omega rate</TableCell>
                <TableCell align="right">Modal reference</TableCell>
                <TableCell align="right">Savings</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {SANDBOX_GPU_TIERS.map((gpu) => {
                const savings =
                  Math.round(
                    ((gpu.modalReferenceUsdPerGpuHour - gpu.usdPerGpuHour) /
                      gpu.modalReferenceUsdPerGpuHour) *
                      1000,
                  ) / 10;
                return (
                  <TableRow key={gpu.id} hover>
                    <TableCell sx={{ fontWeight: 500 }}>
                      {gpu.displayName}
                    </TableCell>
                    <TableCell align="right" sx={TABULAR}>
                      {gpu.vramGb} GB
                    </TableCell>
                    <TableCell align="right" sx={TABULAR}>
                      <Typography variant="body2" fontWeight={600}>
                        ${gpu.usdPerGpuHour.toFixed(2)} / hr
                      </Typography>
                      <Typography variant="caption" color="text.secondary">
                        {gpu.perSecondDisplay}
                      </Typography>
                    </TableCell>
                    <TableCell align="right" sx={TABULAR}>
                      <Typography variant="body2" color="text.secondary">
                        ${gpu.modalReferenceUsdPerGpuHour.toFixed(2)} / hr
                      </Typography>
                    </TableCell>
                    <TableCell align="right" sx={TABULAR}>
                      <Chip
                        size="small"
                        color="success"
                        variant="outlined"
                        label={`-${savings.toFixed(1)}%`}
                      />
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </TableContainer>
      </Box>
    </Stack>
  );
}

function GatewayAndMcpTab() {
  return (
    <Stack spacing={2.5} data-testid="rate-tab-panel-gateway">
      <Box>
        <Typography variant="subtitle2" fontWeight={600} mb={1}>
          AI Gateway (0% model markup · optional log storage)
        </Typography>
        <RateTable
          rows={GATEWAY_RATE_ROWS}
          ariaLabel="AI Gateway rates"
          nameHeader="Gateway capability"
        />
      </Box>
      <Box>
        <Typography variant="subtitle2" fontWeight={600} mb={1}>
          Connectors &amp; Managed MCP
        </Typography>
        <RateTable
          rows={MCP_RATE_ROWS}
          ariaLabel="MCP and connector rates"
          nameHeader="Connector meter"
        />
      </Box>
    </Stack>
  );
}

function LivingMemoryTab() {
  return (
    <Stack spacing={2.5} data-testid="rate-tab-panel-memory">
      <Box>
        <Typography variant="subtitle2" fontWeight={600} mb={1}>
          Agent memory
        </Typography>
        <RateTable
          rows={MEMORY_RATE_ROWS}
          ariaLabel="Agent memory rates"
          nameHeader="Memory meter"
        />
      </Box>
      <Box>
        <Typography variant="subtitle2" fontWeight={600} mb={1}>
          How agent memory compares
        </Typography>
        <TableContainer sx={TABLE_WRAPPER_SX}>
          <Table
            size="small"
            aria-label="Agent memory comparison"
            sx={{ minWidth: 560 }}
          >
            <TableHead>
              <TableRow>
                <TableCell sx={{ width: "22%" }}>Dimension</TableCell>
                {MEMORY_COMPETITOR_COLUMNS.map((col, idx) => (
                  <TableCell
                    key={col}
                    sx={
                      idx === 0
                        ? { fontWeight: 600, color: "primary.main" }
                        : undefined
                    }
                  >
                    {col}
                  </TableCell>
                ))}
              </TableRow>
            </TableHead>
            <TableBody>
              {MEMORY_COMPETITOR_GRID.map((row) => (
                <TableRow key={row.label} hover>
                  <TableCell sx={{ fontWeight: 500 }}>{row.label}</TableCell>
                  {row.values.map((val, idx) => (
                    <TableCell
                      key={`${row.label}-${idx}`}
                      sx={{
                        ...TABULAR,
                        fontWeight: idx === 0 ? 600 : 400,
                        color: idx === 0 ? "text.primary" : "text.secondary",
                      }}
                    >
                      {val}
                    </TableCell>
                  ))}
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </TableContainer>
      </Box>
    </Stack>
  );
}

function ObserveEvalsVoiceTab() {
  return (
    <Stack spacing={2} data-testid="rate-tab-panel-observe">
      <Box>
        <Typography variant="subtitle2" fontWeight={600} mb={1}>
          Observe, Evals, Voice, Console &amp; Managed State
        </Typography>
        <RateTable
          rows={OBSERVE_RATE_ROWS}
          ariaLabel="Observe, Evals, Voice and Console rates"
          nameHeader="Surface"
        />
      </Box>
    </Stack>
  );
}

export default function HostedSandboxesPricingSection({
  pricing,
  pricingV2,
} = {}) {
  const [activeTab, setActiveTab] = useState(RATE_CARD_TABS[0].key);

  return (
    <Section
      variant="panel"
      data-testid="hosted-sandboxes-pricing"
      sx={{
        p: 0,
        borderRadius: "12px",
        overflow: "hidden",
        "& > :last-child": { p: 0 },
      }}
    >
      <Box sx={{ px: { xs: 2, sm: 3 }, pt: 2.5, pb: 1.5 }}>
        <Typography variant="subtitle1" fontWeight={600} component="h2">
          Platform rate card
        </Typography>
        <Typography variant="body2" color="text.secondary">
          1 credit = $1. Usage first draws down what your plan includes, then
          bills at these rates. Simulate is billed as active sandbox time plus
          model credits.
        </Typography>
      </Box>

      <Box
        sx={{
          px: { xs: 1, sm: 2.5 },
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Tabs
          value={activeTab}
          onChange={(_, next) => setActiveTab(next)}
          variant="scrollable"
          scrollButtons="auto"
          allowScrollButtonsMobile
          aria-label="Platform rate card categories"
          data-testid="rate-card-tabs"
        >
          {RATE_CARD_TABS.map((tab) => (
            <Tab
              key={tab.key}
              value={tab.key}
              label={tab.label}
              data-testid={`rate-tab-${tab.key}`}
            />
          ))}
        </Tabs>
      </Box>

      <Divider sx={{ display: "none" }} />

      <Box
        sx={{
          px: { xs: 2, sm: 3 },
          py: 2.5,
          minHeight: 460,
        }}
      >
        {activeTab === "sandboxes" && (
          <SandboxesAndGpusTab pricing={pricing} pricingV2={pricingV2} />
        )}
        {activeTab === "gateway" && <GatewayAndMcpTab />}
        {activeTab === "memory" && <LivingMemoryTab />}
        {activeTab === "observe" && <ObserveEvalsVoiceTab />}
      </Box>
    </Section>
  );
}

SandboxesAndGpusTab.propTypes = {
  pricing: PropTypes.object,
  pricingV2: PropTypes.object,
};

HostedSandboxesPricingSection.propTypes = {
  pricing: PropTypes.object,
  pricingV2: PropTypes.object,
};
