/**
 * Settings › Billing › Data retention & log storage
 *
 * Calm 4-row table placed directly under Spend limit. Reads the server
 * retention response and honors server-returned plan, window options,
 * gateway_log_storage_modes, read_only flags, cost_complete, and pending
 * shortening cancellation.
 */

import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import { useMutation, useQuery } from "@tanstack/react-query";
import {
  Box,
  Button,
  ButtonBase,
  Collapse,
  Link,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableRow,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import ContentSkeleton from "src/components/content-skeleton";
import Iconify from "src/components/iconify";
import ErrorState from "src/components/error-state";
import axios from "src/utils/axios";
import { RouterLink } from "src/routes/components";
import { useOrganization } from "src/contexts/OrganizationContext";
import { logStorageHref } from "src/sections/gateway/settings/settingsLinks";
import {
  formatUsdCents,
  moneySign,
  subtractMoneyValues,
  sumMoneyValues,
} from "src/sections/common/format/money";
import { PLAN_ALIAS_MAP } from "src/sections/settings/PricingV3/constants";
import {
  PLAN_ALLOWED_WINDOWS,
  PLAN_INCLUDED_DAYS,
  PLAN_LABELS,
  RETENTION_ROW_LABELS,
  canonicalDataType,
  getBillingV2Endpoint,
  getHttpStatus,
  normalizeLogStorageMode,
  resolveGatewayLogStorageOptions,
} from "./retentionConstants";
import { formatUtcDate } from "./contractDates";
import { useRetentionReadAgain, wasRefused } from "./useRetentionReadAgain";
import RetentionChangeDialog from "./RetentionChangeDialog";

const ORG_ADMIN_LEVEL = 8;

function isOrgAdminLevel(orgLevel) {
  if (typeof orgLevel === "string" && orgLevel.trim() !== "") {
    const parsed = Number(orgLevel);
    return Number.isFinite(parsed) && parsed >= ORG_ADMIN_LEVEL;
  }
  return typeof orgLevel === "number" && orgLevel >= ORG_ADMIN_LEVEL;
}

const TABULAR = { fontVariantNumeric: "tabular-nums" };

const usd = (value) => formatUsdCents(value, { grouping: true });

function finiteNumber(value) {
  if (value == null || value === "") return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

function logModeLabel(mode, modeOptions) {
  if (!mode) return null;
  const normalized = normalizeLogStorageMode(mode);
  const opt = modeOptions.find((o) => o.key === normalized);
  if (!opt) return null;
  return opt.key === "off"
    ? `${opt.label} · $0`
    : opt.rateLabel
      ? `${opt.label} · ${opt.rateLabel}`
      : opt.label;
}

/** " on Jan 6, 2027", or "" where the reply has no date. */
const effectiveOnText = ({ effective_on: day }) =>
  day ? ` on ${formatUtcDate(day) ?? day}` : "";

/** The status of a row. ``canChange``: its dialog can end the storage. */
function formatRowStatus(
  row,
  modeOptions,
  canChange,
  { grandfatheredDays = null, contractDays = null } = {},
) {
  const days = finiteNumber(row.days);
  const included = finiteNumber(row.included_days);
  const rate = row.extension_usd_per_gb_month ?? row.rate_usd_per_gb_mo ?? null;

  if (row.pending_change?.days != null) {
    return `Shortening to ${row.pending_change.days}d${effectiveOnText(row.pending_change)}`;
  }

  if (row.data_type === "gateway_logs") {
    if (row.mode_from_before) {
      const [{ label }] = resolveGatewayLogStorageOptions([
        row.mode_from_before,
      ]);
      if (canChange) return `${label} · stored as before`;
      return (
        <>
          {`${label} · stored as before, can be switched off in the `}
          <Link
            component={RouterLink}
            href={logStorageHref()}
            color="text.link"
            underline="hover"
          >
            gateway config
          </Link>
        </>
      );
    }
    if (row.mode_of_gateway_config) {
      const [{ label }] = resolveGatewayLogStorageOptions([
        row.mode_of_gateway_config,
      ]);
      if (canChange) return `${label} · stored, set in the gateway config`;
      return (
        <>
          {`${label} · stored, set in the `}
          <Link
            component={RouterLink}
            href={logStorageHref()}
            color="text.link"
            underline="hover"
          >
            gateway config
          </Link>
        </>
      );
    }
    if (row.can_store_as_before && !canChange) {
      return (
        <>
          {"Off · can be switched on again in the "}
          <Link
            component={RouterLink}
            href={logStorageHref()}
            color="text.link"
            underline="hover"
          >
            gateway config
          </Link>
        </>
      );
    }
    const modeText = logModeLabel(
      row.gateway_log_storage_mode ?? row.log_storage_mode,
      modeOptions,
    );
    if (modeText) return modeText;
  }

  if (contractDays != null && days != null && days <= contractDays) {
    return "Included in your contract";
  }
  if (grandfatheredDays != null && days != null && days <= grandfatheredDays) {
    return "Included (earlier plan)";
  }
  if (days != null && included != null && days > included) {
    return rate != null && finiteNumber(rate) != null
      ? `Extended · ${usd(rate)}/GB-mo`
      : "Extended retention";
  }
  return "Included";
}

function buildRows(apiData, normalizedPlan) {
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
  const defaultRate =
    apiData?.extension_usd_per_gb_month ??
    apiData?.extension_rate_usd_per_gb_mo ??
    null;
  const topLevelLogMode =
    apiData?.gateway_log_storage_mode ||
    apiData?.gateway_log_storage?.mode ||
    apiData?.log_storage_mode ||
    null;
  // Logs are stored in this mode while none is saved here.
  const modeOfGatewayConfig =
    apiData?.gateway_log_storage?.mode_of_gateway_config || undefined;
  // The same, for an organization that was there before storage had a price.
  const modeFromBefore =
    apiData?.gateway_log_storage?.mode_from_before || undefined;
  const topLevelAllowCustomDays = Boolean(apiData?.allow_custom_days);

  if (serverRows && serverRows.length > 0) {
    return serverRows.map((row) => {
      const dataType = canonicalDataType(row.data_type);
      const rowOptions = Array.isArray(row.options)
        ? row.options
        : Array.isArray(row.allowed_windows)
          ? row.allowed_windows
          : allowedWindows;
      const rowRate =
        row.extension_usd_per_gb_month ?? row.rate_usd_per_gb_mo ?? defaultRate;
      const rowLogMode =
        dataType === "gateway_logs"
          ? modeOfGatewayConfig ||
            modeFromBefore ||
            row.gateway_log_storage_mode ||
            row.log_storage_mode ||
            topLevelLogMode
          : undefined;
      return {
        ...row,
        data_type: dataType,
        label: row.label || RETENTION_ROW_LABELS[dataType] || dataType,
        days: finiteNumber(row.days) ?? includedDays,
        included_days: finiteNumber(row.included_days) ?? includedDays,
        options: rowOptions,
        allowed_windows: rowOptions,
        extension_usd_per_gb_month: rowRate,
        rate_usd_per_gb_mo: rowRate,
        gateway_log_storage_mode: rowLogMode,
        log_storage_mode: rowLogMode,
        mode_of_gateway_config:
          dataType === "gateway_logs" ? modeOfGatewayConfig : undefined,
        mode_from_before:
          dataType === "gateway_logs" ? modeFromBefore : undefined,
        can_store_as_before:
          dataType === "gateway_logs" &&
          apiData?.gateway_log_storage?.can_store_as_before === true,
        allow_custom_days: Boolean(
          row.allow_custom_days ?? topLevelAllowCustomDays,
        ),
        // Logged in a month. The row's stored_gb covers its whole window.
        estimated_gb_30d:
          finiteNumber(row.estimated_gb_30d) ??
          (dataType === "gateway_logs"
            ? finiteNumber(apiData?.gateway_log_storage?.gb_month)
            : null),
      };
    });
  }

  return [];
}

// A free organization from before the V2 plans keeps longer windows than
// Developer includes today: its rows say so, the plan's own number does not. A
// row that is not enforced counts every day it keeps as included, so it says
// nothing about the plan.
function headingIncludedDays(rows, planDays, isDeveloper) {
  if (!isDeveloper) return planDays;
  const kept = rows
    .filter((row) => row.enforced !== false && row.included_days > 0)
    .map((row) => row.included_days);
  return kept.length > 0 ? Math.max(planDays, Math.min(...kept)) : planDays;
}

function computeCostBreakdown(retentionData) {
  if (!retentionData || typeof retentionData !== "object") {
    return {
      showRetentionLine: false,
      retentionAmount: null,
      retentionUnmeasured: false,
      showGatewayLogLine: false,
      gatewayLogAmount: null,
      gatewayLogUnmeasured: false,
    };
  }

  const serverRows = Array.isArray(retentionData.data_types)
    ? retentionData.data_types
    : [];
  const measuredRowCosts = serverRows
    .map((r) => r.monthly_cost_usd)
    .filter((v) => v != null && v !== "");

  const gwStorage = retentionData.gateway_log_storage;
  const gwCost = gwStorage?.monthly_cost_usd ?? null;
  const gwUnmeasured = Boolean(
    gwStorage && gwStorage.measured === false && gwStorage.mode !== "off",
  );
  const gwHasPositiveCost = gwCost != null && moneySign(gwCost) > 0;
  const showGatewayLogLine = gwHasPositiveCost || gwUnmeasured;

  const retentionUnmeasured = retentionData.cost_complete === false;

  let retentionAmount = null;
  if (measuredRowCosts.length > 0) {
    retentionAmount = sumMoneyValues(measuredRowCosts);
  } else if (retentionData.extra_retention_monthly_usd != null) {
    retentionAmount = retentionData.extra_retention_monthly_usd;
  } else if (retentionData.monthly_cost_usd != null) {
    retentionAmount =
      gwCost != null
        ? subtractMoneyValues(retentionData.monthly_cost_usd, gwCost)
        : retentionData.monthly_cost_usd;
  }

  const showRetentionLine = retentionUnmeasured || retentionAmount != null;

  return {
    showRetentionLine,
    retentionAmount,
    retentionUnmeasured,
    showGatewayLogLine,
    gatewayLogAmount: gwCost,
    gatewayLogUnmeasured: gwUnmeasured,
  };
}

export default function DataRetentionSection({
  plan,
  defaultCollapsed = false,
}) {
  const headingId = useId();
  const contentId = useId();
  const [expandedChoice, setExpandedChoice] = useState(null);
  const { orgLevel } = useOrganization();
  const canEdit = isOrgAdminLevel(orgLevel);
  const [editingRow, setEditingRow] = useState(null);

  const retentionUrl = getBillingV2Endpoint("retention");
  const updateUrl = getBillingV2Endpoint("retentionUpdate");

  const {
    data: retentionData,
    isLoading,
    isError,
    error,
    refetch,
  } = useQuery({
    // The address is fixed for a build.
    // eslint-disable-next-line @tanstack/query/exhaustive-deps
    queryKey: ["v2-retention"],
    queryFn: () => axios.get(retentionUrl),
    select: (res) => {
      const result = res?.data?.result;
      return result && typeof result === "object" ? result : {};
    },
    enabled: Boolean(retentionUrl),
    meta: { errorHandled: true },
  });

  const { readAgain, readWhatIsSaved } = useRetentionReadAgain();
  const cancelPendingMutation = useMutation({
    mutationFn: (row) =>
      axios.post(updateUrl, {
        data_type: canonicalDataType(row.data_type),
        days: row.days,
      }),
    onSuccess: () => {
      readAgain();
      enqueueSnackbar("Scheduled shortening cancelled", { variant: "success" });
    },
    onError: (err) => {
      if (!wasRefused(err)) return readWhatIsSaved();
      const reason =
        err?.response?.data?.result ??
        err?.result ??
        err?.message ??
        "Could not cancel scheduled shortening";
      enqueueSnackbar(
        typeof reason === "string"
          ? reason
          : "Could not cancel scheduled shortening",
        { variant: "error" },
      );
      return undefined;
    },
  });

  // Hide cleanly when the retention endpoint is not yet deployed (404/501)
  // rather than showing a permanent warning banner to Cloud billing admins.
  const errorStatus = getHttpStatus(error);
  if (
    isError &&
    !retentionData &&
    (errorStatus === 404 || errorStatus === 501)
  ) {
    return null;
  }

  const rawPlan = retentionData?.plan || plan;
  const normalizedPlan = PLAN_ALIAS_MAP[rawPlan] || "developer";
  const isDeveloper = normalizedPlan === "developer";
  const isV2Subscription = retentionData?.is_v2_subscription !== false;
  const planDefaultDays = PLAN_INCLUDED_DAYS[normalizedPlan] ?? 14;
  const includedDays =
    finiteNumber(retentionData?.included_days) ?? planDefaultDays;
  const gatewayLogModeOptions = resolveGatewayLogStorageOptions(
    retentionData?.gateway_log_storage_modes,
  );
  const hasServerGatewayModes =
    Array.isArray(retentionData?.gateway_log_storage_modes) &&
    retentionData.gateway_log_storage_modes.length > 0;
  const rows = buildRows(retentionData, normalizedPlan);
  const shownIncludedDays = headingIncludedDays(
    rows,
    includedDays,
    isDeveloper,
  );

  const {
    showRetentionLine,
    retentionAmount,
    retentionUnmeasured,
    showGatewayLogLine,
    gatewayLogAmount,
    gatewayLogUnmeasured,
  } = computeCostBreakdown(retentionData);
  const planMinUsd = retentionData?.plan_minimum_usd ?? null;
  const hasPlanMin = planMinUsd != null && moneySign(planMinUsd) > 0;
  const countsTowardMinimum = retentionData?.counts_toward_minimum;

  const minimumSuffix = hasPlanMin
    ? ` · counts toward your ${usd(planMinUsd)} usage minimum`
    : countsTowardMinimum
      ? " · counts toward your monthly usage minimum"
      : "";

  const hasExtendedCharge =
    retentionAmount != null && moneySign(retentionAmount) > 0;
  // The server puts the days of a contract in ``included_days`` too, so they are
  // told from those of an earlier plan by this field alone.
  const agreedDays = finiteNumber(retentionData?.contract_retention_days);
  const contractDays = agreedDays > 0 ? agreedDays : null;
  const grandfatheredDays = (() => {
    if (contractDays != null) return null;
    if (normalizedPlan === "enterprise") return null;
    if (shownIncludedDays > planDefaultDays) return shownIncludedDays;
    // A row that is not enforced, or is being shortened, is not kept for good.
    if (rows.some((r) => r.pending_change?.days != null)) return null;
    const rowDays = rows
      .filter((r) => r.enforced !== false)
      .map((r) => finiteNumber(r.days))
      .filter((d) => d != null);
    if (
      (isDeveloper || !isV2Subscription) &&
      !hasExtendedCharge &&
      rowDays.length > 0 &&
      rowDays.every((d) => d === rowDays[0] && d > planDefaultDays)
    ) {
      return rowDays[0];
    }
    return null;
  })();

  let includedSummary = `Included on ${PLAN_LABELS[normalizedPlan]}: ${shownIncludedDays} days`;
  if (contractDays != null) {
    includedSummary = `Included in your contract: ${contractDays} days`;
  } else if (normalizedPlan === "enterprise") {
    includedSummary = `Included on ${PLAN_LABELS[normalizedPlan]}: 1 year+`;
  } else if (grandfatheredDays != null) {
    includedSummary = `Included on ${PLAN_LABELS[normalizedPlan]}: ${planDefaultDays} days · You keep ${grandfatheredDays} days from your earlier plan`;
  }

  // Data will be deleted, or the settings are unknown: open until closed by hand,
  // and named under the closed header.
  const scheduledRows = rows.filter((row) => row.pending_change?.days != null);
  const loadFailed = !isLoading && rows.length === 0;
  const expanded =
    expandedChoice ??
    (!defaultCollapsed || scheduledRows.length > 0 || loadFailed);
  const hasGatewayLogCharge =
    gatewayLogAmount != null && moneySign(gatewayLogAmount) > 0;

  const renderRetentionCostValue = () => {
    if (retentionUnmeasured) {
      if (retentionAmount != null && moneySign(retentionAmount) > 0) {
        return `at least ${usd(retentionAmount)} (Unmeasured)`;
      }
      return "— (Unmeasured)";
    }
    return usd(retentionAmount);
  };

  return (
    <Box
      component="section"
      aria-labelledby={headingId}
      data-testid="data-retention-section"
    >
      {defaultCollapsed ? (
        <ButtonBase
          type="button"
          onClick={() => setExpandedChoice(!expanded)}
          aria-expanded={expanded}
          aria-controls={contentId}
          sx={{
            width: "100%",
            textAlign: "left",
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            px: 2,
            py: 1.5,
            mb: expanded ? 1.5 : 0,
            borderRadius: 1.5,
            border: "1px solid",
            borderColor: "divider",
            bgcolor: "background.paper",
            "&:hover": { bgcolor: "action.hover" },
          }}
        >
          <Stack
            direction={{ xs: "column", sm: "row" }}
            alignItems={{ xs: "flex-start", sm: "baseline" }}
            justifyContent="space-between"
            spacing={0.5}
            sx={{ flex: 1, minWidth: 0, pr: 1 }}
          >
            <Typography
              id={headingId}
              component="h2"
              typography="m1"
              fontWeight={600}
            >
              Data retention &amp; log storage
            </Typography>
            <Typography typography="s3" color="text.secondary" sx={TABULAR}>
              {includedSummary}
            </Typography>
          </Stack>
          <Iconify
            icon={
              expanded
                ? "solar:alt-arrow-up-linear"
                : "solar:alt-arrow-down-linear"
            }
            width={18}
            sx={{ color: "text.secondary", flexShrink: 0 }}
          />
        </ButtonBase>
      ) : (
        <Stack
          direction={{ xs: "column", sm: "row" }}
          alignItems={{ xs: "flex-start", sm: "baseline" }}
          justifyContent="space-between"
          spacing={0.5}
          mb={1.5}
        >
          <Typography
            id={headingId}
            component="h2"
            typography="m1"
            fontWeight={600}
          >
            Data retention &amp; log storage
          </Typography>
          <Typography typography="s3" color="text.secondary" sx={TABULAR}>
            {includedSummary}
          </Typography>
        </Stack>
      )}

      {defaultCollapsed && !expanded && (
        <Stack
          spacing={0.25}
          sx={{ px: 2, pt: 1, "&:empty": { display: "none" } }}
          data-testid="retention-closed-notices"
        >
          {scheduledRows.map((row) => (
            <Typography
              key={row.data_type}
              typography="s2"
              color="warning.main"
              sx={TABULAR}
            >
              {`${row.label}: shortening to ${row.pending_change.days} days${effectiveOnText(row.pending_change)}. Older data will be deleted.`}
            </Typography>
          ))}
          {loadFailed && (
            <Typography typography="s2" color="error.main">
              Your data retention settings couldn&apos;t be loaded. Open to try
              again.
            </Typography>
          )}
          {hasExtendedCharge && (
            <Typography typography="s3" color="text.secondary" sx={TABULAR}>
              {`Extra retention, estimated for a full month: ${renderRetentionCostValue()}`}
            </Typography>
          )}
          {hasGatewayLogCharge && (
            <Typography typography="s3" color="text.secondary" sx={TABULAR}>
              {`Gateway log storage, estimated for a full month: ${usd(gatewayLogAmount)}`}
            </Typography>
          )}
        </Stack>
      )}

      <Collapse in={expanded}>
        <Box id={contentId}>
      {isLoading ? (
        <ContentSkeleton
          variant="rows"
          rows={4}
          label="Loading data retention settings"
        />
      ) : rows.length === 0 ? (
        <ErrorState
          title="Unable to load your current data retention settings"
          detail="Retry before making changes."
          onRetry={() => refetch()}
        />
      ) : (
        <TableContainer
          sx={{
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1.5,
            bgcolor: "background.paper",
          }}
        >
          <Table size="small" aria-label="Data retention and log storage">
            <TableBody>
              {rows.map((row, index) => {
                const isLast = index === rows.length - 1;
                const cellSx = isLast ? { borderBottom: 0 } : undefined;
                const isEnforced =
                  row.enforced !== false && row.enforceable !== false;
                const topReadOnly =
                  retentionData?.read_only === true && row.read_only !== false;
                const gatewayModesLocked =
                  row.data_type === "gateway_logs" &&
                  ((hasServerGatewayModes &&
                    gatewayLogModeOptions.length <= 1) ||
                    (isDeveloper &&
                      !hasServerGatewayModes &&
                      row.read_only !== false));
                const subscriptionBlocksRow =
                  !isV2Subscription && row.read_only !== false;
                const isReadOnly =
                  row.read_only === true ||
                  topReadOnly ||
                  !isEnforced ||
                  subscriptionBlocksRow ||
                  (isDeveloper && row.data_type !== "gateway_logs") ||
                  gatewayModesLocked;
                const readOnlyReason =
                  row.read_only_reason ||
                  retentionData?.read_only_reason ||
                  (!isEnforced
                    ? "Not enforced"
                    : subscriptionBlocksRow
                      ? "Included in current plan"
                      : isDeveloper
                        ? "Fixed"
                        : "Read-only");
                const canChangeRow = canEdit && !isReadOnly;
                // Cancelling keeps the window in force, which the server
                // accepts only while the plan offers that window.
                const canCancelShortening =
                  canChangeRow &&
                  row.pending_change?.days != null &&
                  row.options.includes(row.days);

                return (
                  <TableRow
                    key={row.data_type}
                    data-testid={`retention-row-${row.data_type}`}
                  >
                    <TableCell sx={{ fontWeight: 500, ...cellSx }}>
                      <Typography typography="s1" fontWeight={500}>
                        {row.label}
                      </Typography>
                    </TableCell>
                    <TableCell
                      sx={{ ...TABULAR, whiteSpace: "nowrap", ...cellSx }}
                    >
                      <Typography typography="s1" sx={TABULAR}>
                        {normalizedPlan === "enterprise" &&
                        contractDays == null &&
                        row.days >= 365
                          ? "1 year+"
                          : `${row.days} days`}
                      </Typography>
                    </TableCell>
                    <TableCell
                      sx={{ color: "text.secondary", ...TABULAR, ...cellSx }}
                    >
                      <Typography
                        typography="s2"
                        color="text.secondary"
                        sx={TABULAR}
                      >
                        {formatRowStatus(
                          row,
                          gatewayLogModeOptions,
                          canChangeRow,
                          { grandfatheredDays, contractDays },
                        )}
                      </Typography>
                    </TableCell>
                    <TableCell align="right" sx={cellSx}>
                      <Stack
                        direction="row"
                        spacing={1}
                        justifyContent="flex-end"
                        alignItems="center"
                      >
                        {canCancelShortening && (
                          <Button
                            size="small"
                            variant="text"
                            disabled={cancelPendingMutation.isPending}
                            onClick={() => cancelPendingMutation.mutate(row)}
                            data-testid={`retention-cancel-pending-${row.data_type}`}
                          >
                            Cancel scheduled change
                          </Button>
                        )}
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
                          <Typography typography="s3" color="text.secondary">
                            Not enforced
                          </Typography>
                        ) : canEdit && isReadOnly ? (
                          <Typography typography="s3" color="text.secondary">
                            {readOnlyReason}
                          </Typography>
                        ) : null}
                      </Stack>
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </TableContainer>
      )}

      {(showRetentionLine || showGatewayLogLine) && (
        <Stack spacing={0.25} mt={1.5} data-testid="retention-footer-summary">
          {showRetentionLine && (
            <Typography
              typography="s3"
              color="text.secondary"
              sx={TABULAR}
              data-testid="retention-footer-extra-cost"
            >
              Extra retention, estimated for a full month:{" "}
              {renderRetentionCostValue()}
              {!retentionUnmeasured ? minimumSuffix : ""}
            </Typography>
          )}
          {showGatewayLogLine && (
            <Typography
              typography="s3"
              color="text.secondary"
              sx={TABULAR}
              data-testid="retention-footer-gateway-log-cost"
            >
              Gateway log storage, estimated for a full month:{" "}
              {gatewayLogUnmeasured ? "— (Unmeasured)" : usd(gatewayLogAmount)}
            </Typography>
          )}
        </Stack>
      )}

        </Box>
      </Collapse>

      <RetentionChangeDialog
        open={Boolean(editingRow)}
        row={editingRow}
        plan={normalizedPlan}
        gatewayLogStorageModes={retentionData?.gateway_log_storage_modes}
        onClose={() => setEditingRow(null)}
      />
    </Box>
  );
}

DataRetentionSection.propTypes = {
  plan: PropTypes.string,
  defaultCollapsed: PropTypes.bool,
};
