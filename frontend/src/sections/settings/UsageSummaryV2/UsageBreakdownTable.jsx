/**
 * UsageBreakdownTable — what was used and what it cost, by product group.
 * Each group row expands to its metered items, with the free allowance,
 * billed usage and how the billed part was priced. "Group by: Workspace"
 * swaps in the per-workspace attribution.
 */

import { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  ButtonBase,
  Collapse,
  IconButton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
  useTheme,
} from "@mui/material";

import EmptyState from "src/components/empty-state";
import Iconify from "src/components/iconify";
import Section from "src/components/section";
import { seriesColor } from "src/theme/data-colors";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import { fCurrency, fUsage } from "src/utils/format-number";

import WorkspaceSpendAttribution from "./WorkspaceSpendAttribution";
import { buildProductGroups, fMoney } from "./usage-pricing";

// ── Usage number formatting ───────────────────────────────────────────────

const DISCRETE_UNITS = new Set([
  "events",
  "requests",
  "hits",
  "tokens",
  "calls",
  "runs",
]);

const isDiscreteUnit = (unit) => DISCRETE_UNITS.has(unit);

function normalizeUsageValue(value, unit) {
  const numericValue = Number(value || 0);
  if (!Number.isFinite(numericValue)) return 0;
  return isDiscreteUnit(unit) ? Math.round(numericValue) : numericValue;
}

function formatUsageNumber(value, unit, { exact = false } = {}) {
  const n = normalizeUsageValue(value, unit);
  if (n === 0) return "0";
  if (exact) {
    return n.toLocaleString(undefined, {
      maximumFractionDigits: isDiscreteUnit(unit) ? 0 : 4,
    });
  }
  if (n >= 1e9) return `${(n / 1e9).toFixed(1)}B`;
  if (n >= 1e6) return `${(n / 1e6).toFixed(1)}M`;
  if (n >= 1e3) return `${(n / 1e3).toFixed(1)}K`;
  if (Number.isInteger(n)) return n.toLocaleString();
  return n.toFixed(1);
}

const formatUsage = (value, unit, options) =>
  `${formatUsageNumber(value, unit, options)} ${unit}`;

function getSingularUnit(unit) {
  if (!unit) return "unit";
  if (/^[A-Z]+$/.test(unit)) return unit;
  return unit.endsWith("s") ? unit.slice(0, -1) : unit;
}

function formatTierRate(rateStr) {
  if (rateStr == null) return "$0";
  const num = parseFloat(String(rateStr).replace(/[^0-9.-]/g, ""));
  if (!Number.isFinite(num) || num === 0) return "$0";
  return fCurrency(num, true);
}

const formatShare = (share) => {
  if (!(share > 0)) return "0%";
  if (share < 1) return "<1%";
  return `${Math.round(share)}%`;
};

// ── Column layout shared by the outer table and expanded rows ─────────────

const COLUMNS = [
  { key: "product", width: "38%" },
  { key: "usage", width: "34%" },
  { key: "cost", width: "14%", align: "right" },
  { key: "share", width: "14%", align: "right" },
];

function ColGroup() {
  return (
    <colgroup>
      {COLUMNS.map((col) => (
        <col key={col.key} style={{ width: col.width }} />
      ))}
    </colgroup>
  );
}

const numericCell = { fontVariantNumeric: "tabular-nums" };

// ── Rows ──────────────────────────────────────────────────────────────────

function TierTable({ dim }) {
  const unit = dim.display_unit;
  return (
    <Table size="small" aria-label={`How ${dim.display_name} was billed`}>
      <TableHead>
        <TableRow sx={{ height: TABLE_HEADER_HEIGHT.compact }}>
          <TableCell>{`Range${unit ? ` (${unit})` : ""}`}</TableCell>
          <TableCell align="right">Used</TableCell>
          <TableCell align="right">Rate</TableCell>
          <TableCell align="right">Cost</TableCell>
        </TableRow>
      </TableHead>
      <TableBody>
        {dim.tier_breakdown.map((tier, idx) => (
          <TableRow key={idx} sx={{ height: ROW_HEIGHT.compact }}>
            <TableCell>{tier.range}</TableCell>
            <TableCell align="right" sx={numericCell}>
              {fUsage(tier.usage, unit)}
            </TableCell>
            <TableCell align="right" sx={numericCell}>
              {`${formatTierRate(tier.rate)}/${getSingularUnit(unit)}`}
            </TableCell>
            <TableCell align="right" sx={numericCell}>
              {fMoney(tier.cost)}
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}

function DimensionRow({ dim, total, periodMonthCount }) {
  const hasBillableBreakdown =
    Array.isArray(dim.tier_breakdown) &&
    dim.tier_breakdown.length > 0 &&
    (Number(dim.estimated_cost || 0) > 0 ||
      (Number(dim.free_allowance || 0) > 0 &&
        Number(dim.current_usage || 0) > Number(dim.free_allowance || 0)));
  const [tiersOpen, setTiersOpen] = useState(hasBillableBreakdown);
  const unit = dim.display_unit;
  const exact = isDiscreteUnit(unit);
  const displayedUsage = exact
    ? dim.current_usage_raw ?? dim.current_usage
    : dim.current_usage;
  const currentUsage = normalizeUsageValue(dim.current_usage, unit);
  const projectedUsage = normalizeUsageValue(dim.projected_usage, unit);
  const freeAllowance = normalizeUsageValue(
    (dim.free_allowance || 0) * periodMonthCount,
    unit,
  );
  const billableUsage = Math.max(
    0,
    normalizeUsageValue(displayedUsage, unit) - freeAllowance,
  );
  const dimCost = Number(dim.estimated_cost || 0);
  const hasTiers =
    Array.isArray(dim.tier_breakdown) && dim.tier_breakdown.length > 0;

  let allowanceText = null;
  if (freeAllowance > 0 && billableUsage > 0) {
    allowanceText = `${formatUsageNumber(freeAllowance, unit, {
      exact: true,
    })} free + ${formatUsageNumber(billableUsage, unit, { exact: true })} billed`;
  } else if (freeAllowance > 0) {
    allowanceText = `of ${formatUsage(freeAllowance, unit, { exact })} free`;
  }

  return (
    <>
      <TableRow
        data-testid={`metering-row-${dim.key}`}
        sx={{ height: ROW_HEIGHT.twoLine, verticalAlign: "top" }}
      >
        <TableCell sx={{ pl: 6.5 }}>
          <Typography variant="s1" component="div" color="text.primary">
            {dim.display_name}
          </Typography>
          {hasTiers && (
            <ButtonBase
              onClick={() => setTiersOpen((open) => !open)}
              aria-expanded={tiersOpen}
              sx={{
                mt: 0.25,
                gap: 0.25,
                borderRadius: 0.5,
                color: "text.secondary",
                "&:hover": { color: "text.primary" },
              }}
            >
              <Typography variant="s3">How this was billed</Typography>
              <Iconify
                icon="solar:alt-arrow-down-linear"
                width={12}
                sx={{
                  transform: tiersOpen ? "rotate(180deg)" : "none",
                  transition: "transform 0.2s",
                }}
              />
            </ButtonBase>
          )}
        </TableCell>
        <TableCell sx={numericCell}>
          <Typography variant="s1" component="div" color="text.primary">
            {formatUsage(displayedUsage, unit, { exact })}
          </Typography>
          {allowanceText && (
            <Typography variant="s3" component="div" color="text.secondary">
              {allowanceText}
            </Typography>
          )}
          {projectedUsage > currentUsage && (
            <Typography variant="s3" component="div" color="text.secondary">
              {`~${formatUsage(projectedUsage, unit)} projected`}
            </Typography>
          )}
        </TableCell>
        <TableCell align="right" sx={numericCell}>
          {fMoney(dimCost)}
        </TableCell>
        <TableCell
          align="right"
          sx={{ ...numericCell, color: "text.secondary" }}
        >
          {formatShare(total > 0 ? (dimCost / total) * 100 : 0)}
        </TableCell>
      </TableRow>
      {hasTiers && (
        <TableRow>
          <TableCell
            colSpan={4}
            sx={{ p: 0, borderBottom: tiersOpen ? undefined : 0 }}
          >
            <Collapse in={tiersOpen}>
              <Box sx={{ pl: 6.5, pr: 1.5, py: 1 }}>
                <TierTable dim={dim} />
              </Box>
            </Collapse>
          </TableCell>
        </TableRow>
      )}
    </>
  );
}

function GroupRow({ group, total, periodMonthCount }) {
  const theme = useTheme();
  const [open, setOpen] = useState(false);
  const label = group.label;
  return (
    <>
      <TableRow
        hover
        data-testid={`usage-group-${group.key}`}
        onClick={() => setOpen((prev) => !prev)}
        sx={{ height: ROW_HEIGHT.default, cursor: "pointer" }}
      >
        <TableCell>
          <Stack direction="row" alignItems="center" spacing={1}>
            <IconButton
              size="small"
              aria-label={`${open ? "Hide" : "Show"} ${label} details`}
              aria-expanded={open}
              onClick={(event) => {
                event.stopPropagation();
                setOpen((prev) => !prev);
              }}
              sx={{ p: 0.25 }}
            >
              <Iconify
                icon="solar:alt-arrow-right-linear"
                width={16}
                sx={{
                  transform: open ? "rotate(90deg)" : "none",
                  transition: "transform 0.2s",
                }}
              />
            </IconButton>
            <Box
              aria-hidden
              sx={{
                width: 8,
                height: 8,
                borderRadius: 0.25,
                flexShrink: 0,
                bgcolor: seriesColor(theme, group.colorIndex),
              }}
            />
            <Typography
              variant="s1"
              fontWeight={500}
              color="text.primary"
              noWrap
            >
              {label}
            </Typography>
          </Stack>
        </TableCell>
        <TableCell sx={{ color: "text.secondary" }}>
          {`${group.dimensions.length} ${
            group.dimensions.length === 1 ? "item" : "items"
          }`}
        </TableCell>
        <TableCell align="right" sx={{ ...numericCell, fontWeight: 500 }}>
          {fMoney(group.cost)}
        </TableCell>
        <TableCell
          align="right"
          sx={{ ...numericCell, color: "text.secondary" }}
        >
          {formatShare(group.share)}
        </TableCell>
      </TableRow>
      <TableRow>
        <TableCell
          colSpan={4}
          sx={{ p: 0, borderBottom: open ? undefined : 0 }}
        >
          {/* No unmountOnExit: the items stay mounted (and findable) while closed. */}
          <Collapse in={open}>
            <Table size="small" sx={{ tableLayout: "fixed" }}>
              <ColGroup />
              <TableBody>
                {group.dimensions.map((dim) => (
                  <DimensionRow
                    key={dim.key}
                    dim={dim}
                    total={total}
                    periodMonthCount={periodMonthCount}
                  />
                ))}
              </TableBody>
            </Table>
          </Collapse>
        </TableCell>
      </TableRow>
    </>
  );
}

// ── Table ─────────────────────────────────────────────────────────────────

export default function UsageBreakdownTable({
  dimensions,
  platformFee,
  addonFeesUsd = 0,
  addons = null,
  planMinimumUsd = 0,
  planMinimumProrated = false,
  periodMonthCount,
  period,
  periodEnd,
}) {
  const [groupBy, setGroupBy] = useState("product");
  const fee = Number(platformFee) > 0 ? Number(platformFee) : 0;
  const addonSummary =
    Number(addonFeesUsd) > 0
      ? Array.isArray(addons) && addons.length > 0
        ? addons
            .map(
              (a) =>
                `${a.display_name || a.key} (${fMoney(a.monthly_usd)})`,
            )
            .join(" · ")
        : `Add-ons ${fMoney(addonFeesUsd)}`
      : null;
  const feeDetail = [
    Number(planMinimumUsd) > 0
      ? `Plan minimum ${fMoney(planMinimumUsd)}${
          planMinimumProrated ? " (prorated)" : ""
        }`
      : null,
    addonSummary,
  ]
    .filter(Boolean)
    .join(" · ");
  const usageTotal = (dimensions || []).reduce(
    (sum, dim) => sum + Number(dim.estimated_cost || 0),
    0,
  );
  const total = usageTotal + fee;
  const groups = buildProductGroups(dimensions, total);

  const toggle = (
    <Stack direction="row" alignItems="center" spacing={1}>
      <Typography variant="s3" color="text.secondary" id="usage-group-by-label">
        Group by
      </Typography>
      <ToggleButtonGroup
        size="small"
        exclusive
        value={groupBy}
        onChange={(_, value) => value && setGroupBy(value)}
        aria-labelledby="usage-group-by-label"
      >
        <ToggleButton value="product">Product</ToggleButton>
        <ToggleButton value="workspace">Workspace</ToggleButton>
      </ToggleButtonGroup>
    </Stack>
  );

  let body;
  if (groupBy === "workspace") {
    body = (
      <WorkspaceSpendAttribution
        dimensions={dimensions || []}
        period={period}
        periodEnd={periodEnd}
      />
    );
  } else if (groups.length === 0 && fee === 0) {
    body = (
      <EmptyState
        icon="solar:pie-chart-2-linear"
        title="No usage data"
        description="Start using FutureAGI features and your usage will appear here."
        sx={{ py: 6 }}
      />
    );
  } else {
    body = (
      <Table
        size="small"
        sx={{ tableLayout: "fixed" }}
        data-testid="usage-breakdown-table"
      >
        <ColGroup />
        <TableHead>
          <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
            <TableCell>Product</TableCell>
            <TableCell>Usage</TableCell>
            <TableCell align="right">Cost</TableCell>
            <TableCell align="right">% of total</TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {groups.map((group) => (
            <GroupRow
              key={group.key}
              group={group}
              total={total}
              periodMonthCount={periodMonthCount}
            />
          ))}
          {fee > 0 && (
            <TableRow
              sx={{ height: ROW_HEIGHT.default }}
              data-testid="usage-plan-and-addon-fees-row"
            >
              <TableCell sx={{ pl: 4.75 }}>Plan &amp; add-on fees</TableCell>
              <TableCell sx={{ color: "text.secondary" }}>
                {feeDetail || null}
              </TableCell>
              <TableCell align="right" sx={{ ...numericCell, fontWeight: 500 }}>
                {fMoney(fee)}
              </TableCell>
              <TableCell
                align="right"
                sx={{ ...numericCell, color: "text.secondary" }}
              >
                {formatShare(total > 0 ? (fee / total) * 100 : 0)}
              </TableCell>
            </TableRow>
          )}
        </TableBody>
      </Table>
    );
  }

  return (
    <Section title="Breakdown" actions={toggle} data-testid="usage-breakdown">
      {body}
    </Section>
  );
}

const dimensionPropType = PropTypes.shape({
  key: PropTypes.string,
  display_name: PropTypes.string,
  current_usage: PropTypes.number,
  current_usage_raw: PropTypes.number,
  projected_usage: PropTypes.number,
  free_allowance: PropTypes.number,
  estimated_cost: PropTypes.number,
  display_unit: PropTypes.string,
  tier_breakdown: PropTypes.arrayOf(
    PropTypes.shape({
      range: PropTypes.string,
      rate: PropTypes.string,
      cost: PropTypes.number,
    }),
  ),
});

TierTable.propTypes = { dim: dimensionPropType.isRequired };

DimensionRow.propTypes = {
  dim: dimensionPropType.isRequired,
  total: PropTypes.number.isRequired,
  periodMonthCount: PropTypes.number.isRequired,
};

GroupRow.propTypes = {
  group: PropTypes.shape({
    key: PropTypes.string.isRequired,
    label: PropTypes.string.isRequired,
    colorIndex: PropTypes.number,
    cost: PropTypes.number,
    share: PropTypes.number,
    dimensions: PropTypes.arrayOf(dimensionPropType).isRequired,
  }).isRequired,
  total: PropTypes.number.isRequired,
  periodMonthCount: PropTypes.number.isRequired,
};

UsageBreakdownTable.propTypes = {
  dimensions: PropTypes.arrayOf(dimensionPropType),
  platformFee: PropTypes.number,
  addonFeesUsd: PropTypes.number,
  addons: PropTypes.arrayOf(
    PropTypes.shape({
      key: PropTypes.string,
      display_name: PropTypes.string,
      monthly_usd: PropTypes.number,
    }),
  ),
  planMinimumUsd: PropTypes.number,
  planMinimumProrated: PropTypes.bool,
  periodMonthCount: PropTypes.number.isRequired,
  period: PropTypes.string,
  periodEnd: PropTypes.string,
};
