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
  alpha,
} from "@mui/material";
import Section from "src/components/section";

import {
  CONCURRENCY_LADDER,
  GATEWAY_RATE_ROWS,
  HOSTED_SANDBOX_DIMENSIONS,
  HOSTED_SANDBOX_EXTRA_DIMENSIONS,
  MCP_RATE_ROWS,
  MEMORY_COMPETITOR_COLUMNS,
  MEMORY_COMPETITOR_GRID,
  MEMORY_RATE_ROWS,
  OBSERVE_RATE_ROWS,
  RATE_CARD_TABS,
  SANDBOX_GPU_TIERS,
} from "./hostedSandboxPricing";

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
              <TableCell sx={{ fontWeight: 600, ...TABULAR }}>{row.rate}</TableCell>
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

function SandboxesAndGpusTab() {
  const allSandboxDimensions = [
    ...HOSTED_SANDBOX_DIMENSIONS,
    ...HOSTED_SANDBOX_EXTRA_DIMENSIONS,
  ];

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
          bgcolor: (theme) =>
            alpha(
              theme.palette.primary.main,
              theme.palette.mode === "dark" ? 0.08 : 0.03,
            ),
        }}
      >
        <Box>
          <Typography variant="subtitle2" fontWeight={600} sx={TABULAR}>
            $0.048 / vCPU-hr + $0.015 / GiB-hr = $0.156 / hr (2 vCPU · 4 GiB)
          </Typography>
          <Typography variant="caption" color="text.secondary">
            Billed strictly per active second. Paused, hibernated, and
            approval-wait time is $0.00.
          </Typography>
        </Box>
        <Stack direction="row" spacing={0.75} flexWrap="wrap" useFlexGap>
          <Chip size="small" label="$0.00001333 / vCPU-s" variant="outlined" sx={TABULAR} />
          <Chip size="small" label="$0.00000417 / GiB-s" variant="outlined" sx={TABULAR} />
        </Stack>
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
          {CONCURRENCY_LADDER.map((tier) => (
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
              <Typography variant="caption" color="text.secondary" fontWeight={600}>
                {tier.name}
              </Typography>
              <Typography variant="subtitle1" fontWeight={700} sx={TABULAR}>
                {tier.concurrent} concurrent
              </Typography>
              <Typography variant="body2" fontWeight={500} sx={TABULAR}>
                {tier.session} max session
              </Typography>
              <Typography variant="caption" color="text.secondary" display="block" mt={0.25}>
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
          <Table size="small" aria-label="Active-only sandbox and storage rates" sx={{ minWidth: 520 }}>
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
            All plans (1 / 8 / 32 / Custom GPUs) · billed per active second · $0.00 paused · 7–19% below Modal
          </Typography>
        </Stack>
        <TableContainer sx={TABLE_WRAPPER_SX}>
          <Table size="small" aria-label="On-demand GPU rates" sx={{ minWidth: 540 }}>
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
                const savings = Math.round(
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
          Connectors &amp; Managed MCP (~20% below Composio)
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
                    sx={idx === 0 ? { fontWeight: 600, color: "primary.main" } : undefined}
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

export default function HostedSandboxesPricingSection() {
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
          bills at these rates. Model provider costs pass through at cost.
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
        {activeTab === "sandboxes" && <SandboxesAndGpusTab />}
        {activeTab === "gateway" && <GatewayAndMcpTab />}
        {activeTab === "memory" && <LivingMemoryTab />}
        {activeTab === "observe" && <ObserveEvalsVoiceTab />}
      </Box>
    </Section>
  );
}
