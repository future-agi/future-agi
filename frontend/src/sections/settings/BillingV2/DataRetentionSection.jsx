/**
 * Settings › Billing › Data retention & log storage
 *
 * Calm 4-row table placed directly under Spend limit:
 *  - Traces & spans (Dev 14d read-only, Team 30d | 90d, Business 90d | 180d | 365d)
 *  - Gateway logs (Off $0 | Raw gateway logs $0.50/GB | Full Observe traces $1.00/GB)
 *  - Eval results
 *  - Simulation recordings
 *
 * Reads GET /usage/v2/retention/. Never invents dollar totals or GB usage when
 * the server doesn't send them. Only Owner/Admin can open the Change modal.
 */

import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import { useQuery } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  Skeleton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableRow,
  Typography,
} from "@mui/material";
import axios, { endpoints } from "src/utils/axios";
import { useOrganization } from "src/contexts/OrganizationContext";
import { formatExactMoney } from "src/sections/common/format/money";
import { PLAN_ALIAS_MAP } from "src/sections/settings/PricingV3/constants";
import BillingCard from "./BillingCard";
import { useRawBillingSettings } from "./useRawBillingSettings";
import RetentionChangeDialog, {
  GATEWAY_LOG_STORAGE_OPTIONS,
  normalizeLogStorageMode,
} from "./RetentionChangeDialog";

const ORG_ADMIN_LEVEL = 8;

function isOrgAdminLevel(orgLevel) {
  if (typeof orgLevel === "string" && orgLevel.trim() !== "") {
    const parsed = Number(orgLevel);
    return Number.isFinite(parsed) && parsed >= ORG_ADMIN_LEVEL;
  }
  return typeof orgLevel === "number" && orgLevel >= ORG_ADMIN_LEVEL;
}

const TABULAR = { fontVariantNumeric: "tabular-nums" };

const usd = (value) => formatExactMoney(value, { grouping: true });

export const RETENTION_ENDPOINT = "/usage/v2/retention/";

const PLAN_INCLUDED_DAYS = Object.freeze({
  developer: 14,
  team: 30,
  business: 90,
  enterprise: 365,
});

const PLAN_ALLOWED_WINDOWS = Object.freeze({
  developer: [14],
  team: [30, 90],
  business: [90, 180, 365],
  enterprise: [90, 180, 365, 730],
});

const PLAN_LABELS = Object.freeze({
  developer: "Developer",
  team: "Team",
  business: "Business",
  enterprise: "Enterprise",
});

const DEFAULT_ROWS = Object.freeze([
  Object.freeze({ data_type: "traces", label: "Traces & spans" }),
  Object.freeze({ data_type: "gateway_logs", label: "Gateway logs" }),
  Object.freeze({ data_type: "eval_results", label: "Eval results" }),
  Object.freeze({
    data_type: "simulation_recordings",
    label: "Simulation recordings",
  }),
]);

const ROW_LABELS = Object.freeze({
  traces: "Traces & spans",
  gateway_logs: "Gateway logs",
  eval_results: "Eval results",
  sim_recordings: "Simulation recordings",
  simulation_recordings: "Simulation recordings",
});

function canonicalDataType(dataType) {
  return dataType === "sim_recordings" ? "simulation_recordings" : dataType;
}

function finiteNumber(value) {
  if (value == null || value === "") return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

function logModeLabel(mode) {
  if (!mode) return null;
  const normalized = normalizeLogStorageMode(mode);
  const opt = GATEWAY_LOG_STORAGE_OPTIONS.find((o) => o.key === normalized);
  if (!opt) return null;
  return opt.key === "off"
    ? "Off · $0"
    : `${opt.label} · ${opt.rateLabel}`;
}

function formatRowStatus(row) {
  const days = finiteNumber(row.days);
  const included = finiteNumber(row.included_days);
  const rate = finiteNumber(
    row.extension_usd_per_gb_month ?? row.rate_usd_per_gb_mo,
  );

  if (row.pending_change?.days != null) {
    const effectiveOn = row.pending_change.effective_on
      ? ` on ${row.pending_change.effective_on}`
      : "";
    return `Shortening to ${row.pending_change.days}d${effectiveOn}`;
  }

  if (row.data_type === "gateway_logs") {
    const modeText = logModeLabel(
      row.gateway_log_storage_mode ?? row.log_storage_mode,
    );
    if (modeText) return modeText;
  }

  if (days != null && included != null && days > included) {
    return rate != null
      ? `Extended · ${usd(rate)}/GB-mo`
      : "Extended retention";
  }
  return "Included";
}

function buildRows(apiData, normalizedPlan, fallbackLogMode) {
  const serverRows = Array.isArray(apiData?.data_types)
    ? apiData.data_types
    : Array.isArray(apiData?.rows)
      ? apiData.rows
      : Array.isArray(apiData?.policies)
        ? apiData.policies
        : null;

  const includedDays =
    finiteNumber(apiData?.included_days) ??
    PLAN_INCLUDED_DAYS[normalizedPlan] ??
    30;
  const allowedWindows = Array.isArray(apiData?.options)
    ? apiData.options
    : PLAN_ALLOWED_WINDOWS[normalizedPlan] || PLAN_ALLOWED_WINDOWS.team;
  const defaultRate = finiteNumber(
    apiData?.extension_usd_per_gb_month ?? apiData?.extension_rate_usd_per_gb_mo,
  );
  const topLevelLogMode =
    apiData?.gateway_log_storage_mode ||
    apiData?.gateway_log_storage?.mode ||
    apiData?.log_storage_mode ||
    fallbackLogMode ||
    null;

  if (serverRows && serverRows.length > 0) {
    return serverRows.map((row) => {
      const dataType = canonicalDataType(row.data_type);
      const rowOptions = Array.isArray(row.options)
        ? row.options
        : Array.isArray(row.allowed_windows)
          ? row.allowed_windows
          : allowedWindows;
      const rowRate =
        finiteNumber(row.extension_usd_per_gb_month) ??
        finiteNumber(row.rate_usd_per_gb_mo) ??
        defaultRate;
      const rowLogMode =
        dataType === "gateway_logs"
          ? row.gateway_log_storage_mode ||
            row.log_storage_mode ||
            topLevelLogMode
          : undefined;
      return {
        ...row,
        data_type: dataType,
        label: row.label || ROW_LABELS[dataType] || dataType,
        days: finiteNumber(row.days) ?? includedDays,
        included_days: finiteNumber(row.included_days) ?? includedDays,
        options: rowOptions,
        allowed_windows: rowOptions,
        extension_usd_per_gb_month: rowRate,
        rate_usd_per_gb_mo: rowRate,
        gateway_log_storage_mode: rowLogMode,
        log_storage_mode: rowLogMode,
        estimated_gb_30d:
          finiteNumber(row.stored_gb) ??
          finiteNumber(row.estimated_gb_30d) ??
          (dataType === "gateway_logs"
            ? finiteNumber(apiData?.gateway_log_storage?.gb_month)
            : null),
      };
    });
  }

  return DEFAULT_ROWS.map((base) => ({
    ...base,
    days: includedDays,
    included_days: includedDays,
    options: allowedWindows,
    allowed_windows: allowedWindows,
    extension_usd_per_gb_month: defaultRate,
    rate_usd_per_gb_mo: defaultRate,
    gateway_log_storage_mode:
      base.data_type === "gateway_logs" ? topLevelLogMode : undefined,
    log_storage_mode:
      base.data_type === "gateway_logs" ? topLevelLogMode : undefined,
  }));
}

export default function DataRetentionSection({ plan }) {
  const headingId = useId();
  const { orgLevel } = useOrganization();
  const canEdit = isOrgAdminLevel(orgLevel);
  const [editingRow, setEditingRow] = useState(null);
  const { data: rawSettings } = useRawBillingSettings();

  const retentionUrl =
    endpoints?.settings?.v2?.retention || RETENTION_ENDPOINT;

  const {
    data: retentionData,
    isLoading,
    isError,
    refetch,
  } = useQuery({
    queryKey: ["v2-retention"],
    queryFn: () => axios.get(retentionUrl),
    select: (res) => {
      const result = res?.data?.result;
      return result && typeof result === "object" ? result : {};
    },
    enabled: Boolean(retentionUrl),
    meta: { errorHandled: true },
  });

  const normalizedPlan =
    PLAN_ALIAS_MAP[retentionData?.plan || plan] || "developer";
  const isDeveloper = normalizedPlan === "developer";
  const includedDays =
    finiteNumber(retentionData?.included_days) ??
    PLAN_INCLUDED_DAYS[normalizedPlan] ??
    14;
  const rows = buildRows(
    retentionData,
    normalizedPlan,
    rawSettings?.gateway_log_storage_mode ?? rawSettings?.log_storage_mode,
  );

  const extraMonthlyUsd = finiteNumber(
    retentionData?.monthly_cost_usd ??
      retentionData?.extra_retention_monthly_usd,
  );
  const planMinUsd = finiteNumber(retentionData?.plan_minimum_usd);
  const countsTowardMinimum = retentionData?.counts_toward_minimum;

  return (
    <BillingCard
      aria-labelledby={headingId}
      data-testid="data-retention-section"
    >
      <Stack
        direction={{ xs: "column", sm: "row" }}
        alignItems={{ xs: "flex-start", sm: "baseline" }}
        justifyContent="space-between"
        spacing={0.5}
        mb={2}
      >
        <Typography id={headingId} component="h2" variant="subtitle1" fontWeight={600}>
          Data retention &amp; log storage
        </Typography>
        <Typography variant="caption" color="text.secondary" sx={TABULAR}>
          Included on {PLAN_LABELS[normalizedPlan]}:{" "}
          {normalizedPlan === "enterprise" ? "1 year+" : `${includedDays} days`}
        </Typography>
      </Stack>

      {isLoading ? (
        <Stack spacing={1.25}>
          {[1, 2, 3, 4].map((i) => (
            <Skeleton key={i} variant="rounded" height={36} />
          ))}
        </Stack>
      ) : isError && !retentionData ? (
        <Alert
          severity="warning"
          action={
            <Button size="small" color="inherit" onClick={() => refetch()}>
              Retry
            </Button>
          }
        >
          Unable to load your current data retention settings. Retry before making changes.
        </Alert>
      ) : (
        <Box sx={{ overflowX: "auto" }}>
          <Table size="small" aria-label="Data retention and log storage">
            <TableBody>
              {rows.map((row, index) => {
                const isLast = index === rows.length - 1;
                const cellSx = isLast ? { borderBottom: 0 } : undefined;
                const isEnforced =
                  row.enforced !== false && row.enforceable !== false;
                const isReadOnly = row.read_only === true || !isEnforced;
                const canChangeRow =
                  canEdit &&
                  !isReadOnly &&
                  (!isDeveloper || row.data_type === "gateway_logs");
                return (
                  <TableRow
                    key={row.data_type}
                    data-testid={`retention-row-${row.data_type}`}
                  >
                    <TableCell sx={{ pl: 0, fontWeight: 500, ...cellSx }}>
                      {row.label}
                    </TableCell>
                    <TableCell sx={{ ...TABULAR, whiteSpace: "nowrap", ...cellSx }}>
                      {normalizedPlan === "enterprise" && row.days >= 365
                        ? "1 year+"
                        : `${row.days} days`}
                    </TableCell>
                    <TableCell sx={{ color: "text.secondary", ...TABULAR, ...cellSx }}>
                      {formatRowStatus(row)}
                    </TableCell>
                    <TableCell align="right" sx={{ pr: 0, ...cellSx }}>
                      {canChangeRow ? (
                        <Button
                          size="small"
                          variant="outlined"
                          onClick={() => setEditingRow(row)}
                          aria-label={`Change ${row.label}`}
                          data-testid={`retention-change-${row.data_type}`}
                        >
                          Change
                        </Button>
                      ) : !isEnforced ? (
                        <Typography variant="caption" color="text.secondary">
                          Not enforced
                        </Typography>
                      ) : isDeveloper && canEdit ? (
                        <Typography variant="caption" color="text.secondary">
                          Fixed
                        </Typography>
                      ) : null}
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </Box>
      )}

      {extraMonthlyUsd != null && (
        <Typography
          variant="caption"
          color="text.secondary"
          display="block"
          mt={1.5}
          sx={TABULAR}
          data-testid="retention-footer-summary"
        >
          Extra retention this month: {usd(extraMonthlyUsd)}
          {planMinUsd != null && planMinUsd > 0
            ? ` · counts toward your ${usd(planMinUsd)} usage minimum`
            : countsTowardMinimum
              ? " · counts toward your monthly usage minimum"
              : ""}
        </Typography>
      )}

      <RetentionChangeDialog
        open={Boolean(editingRow)}
        row={editingRow}
        plan={normalizedPlan}
        onClose={() => setEditingRow(null)}
      />
    </BillingCard>
  );
}

DataRetentionSection.propTypes = {
  plan: PropTypes.string,
};
