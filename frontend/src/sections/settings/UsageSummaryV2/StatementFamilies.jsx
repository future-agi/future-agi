/**
 * Usage by statement family: one row and one dollar subtotal each, opening to
 * the meters in their own units with the rates, free allowance and charge.
 */

import { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  FormControlLabel,
  IconButton,
  Stack,
  Switch,
  Table,
  TableBody,
  TableCell,
  TableRow,
  Typography,
  useTheme,
} from "@mui/material";
import EmptyState from "src/components/empty-state";
import Iconify from "src/components/iconify";
import Section from "src/components/section";
import { seriesColor } from "src/theme/data-colors";
import LoadingValue from "./LoadingValue";
import { planMinimumText } from "./statement-figures";
import { dimensionCost, sharedAllowanceFor } from "./statement-families";
import {
  allowanceText,
  formatTierRate,
  getSingularUnit,
  isDiscreteUnit,
  meterQuantity,
  readableTierRange,
} from "./usage-format";
import { fMoney } from "./usage-pricing";

const numeric = { fontVariantNumeric: "tabular-nums", whiteSpace: "nowrap" };

function MeterRates({ dim, loading }) {
  const unit = dim.display_unit;
  const tiers = Array.isArray(dim.tier_breakdown) ? dim.tier_breakdown : [];
  if (tiers.length === 0) return null;
  const rated = tiers.reduce((sum, tier) => sum + Number(tier.cost || 0), 0);
  const allowanceUsedElsewhere =
    Boolean(sharedAllowanceFor(dim.key)) && dimensionCost(dim) - rated >= 0.01;
  return (
    <Box sx={{ mt: 0.5 }} data-testid={`meter-rates-${dim.key}`}>
      {tiers.map((tier, index) => (
        <Typography
          // eslint-disable-next-line react/no-array-index-key
          key={index}
          variant="caption"
          color="text.secondary"
          display="block"
        >
          {readableTierRange(tier.range, unit)}:{" "}
          {tier.usage != null && (
            <>
              <LoadingValue loading={loading}>
                {meterQuantity(tier.usage, unit)}
              </LoadingValue>
              {" at "}
            </>
          )}
          {`${formatTierRate(tier.rate)}/${getSingularUnit(unit)}`}
          {Number(tier.cost) > 0 && (
            <LoadingValue loading={loading}>
              {`, ${fMoney(tier.cost)}`}
            </LoadingValue>
          )}
        </Typography>
      ))}
      {allowanceUsedElsewhere && (
        <Typography variant="caption" color="text.secondary" display="block">
          Other usage took part of the shared allowance, so more of this usage
          is charged than listed here.
        </Typography>
      )}
    </Box>
  );
}

function MeterRow({ dim, periodMonthCount, loading }) {
  const unit = dim.display_unit;
  const used = isDiscreteUnit(unit)
    ? dim.current_usage_raw ?? dim.current_usage
    : dim.current_usage;
  const allowance = allowanceText(dim, periodMonthCount);
  const projected = Number(dim.projected_usage || 0);
  return (
    <TableRow
      data-testid={`statement-meter-${dim.key}`}
      sx={{ verticalAlign: "top", "& td": { borderBottom: 0 } }}
    >
      <TableCell sx={{ pl: 6 }}>
        <Typography variant="body2">{dim.display_name || dim.key}</Typography>
        <Typography variant="caption" color="text.secondary" display="block">
          <LoadingValue loading={loading}>
            {[
              meterQuantity(used, unit),
              allowance,
              projected > Number(dim.current_usage || 0) &&
                `~${meterQuantity(projected, unit)} projected`,
            ]
              .filter(Boolean)
              .join(" · ")}
          </LoadingValue>
        </Typography>
        <MeterRates dim={dim} loading={loading} />
      </TableCell>
      <TableCell align="right" sx={numeric}>
        <LoadingValue loading={loading}>
          {fMoney(dimensionCost(dim))}
        </LoadingValue>
      </TableCell>
    </TableRow>
  );
}

function FamilyRows({ family, meters, periodMonthCount, loading }) {
  const theme = useTheme();
  const [open, setOpen] = useState(false);
  const contentId = `statement-family-${family.key}-meters`;
  return (
    <>
      <TableRow
        hover
        data-testid={`statement-family-${family.key}`}
        onClick={() => setOpen((shown) => !shown)}
        sx={{ cursor: "pointer" }}
      >
        <TableCell>
          <Stack direction="row" alignItems="center" spacing={1}>
            <IconButton
              size="small"
              aria-label={`${open ? "Hide" : "Show"} ${family.label} details`}
              aria-expanded={open}
              aria-controls={open ? contentId : undefined}
              onClick={(event) => {
                event.stopPropagation();
                setOpen((shown) => !shown);
              }}
            >
              <Iconify
                icon="solar:alt-arrow-right-linear"
                width={14}
                sx={{ transform: open ? "rotate(90deg)" : "none" }}
              />
            </IconButton>
            <Box
              aria-hidden
              sx={{
                width: 8,
                height: 8,
                borderRadius: 0.25,
                flexShrink: 0,
                bgcolor: seriesColor(theme, family.colorIndex),
              }}
            />
            <Box sx={{ minWidth: 0 }}>
              <Typography variant="body2" fontWeight={500}>
                {family.label}
              </Typography>
              <Typography variant="caption" color="text.secondary">
                {family.description}
              </Typography>
            </Box>
          </Stack>
        </TableCell>
        <TableCell align="right" sx={{ ...numeric, fontWeight: 500 }}>
          <LoadingValue loading={loading}>
            {fMoney(family.subtotal)}
          </LoadingValue>
        </TableCell>
      </TableRow>
      {open && (
        <TableRow>
          <TableCell colSpan={2} sx={{ p: 0 }}>
            <Table size="small" id={contentId} aria-label={family.label}>
              <TableBody>
                {meters.map((dim) => (
                  <MeterRow
                    key={dim.key}
                    dim={dim}
                    periodMonthCount={periodMonthCount}
                    loading={loading}
                  />
                ))}
              </TableBody>
            </Table>
          </TableCell>
        </TableRow>
      )}
    </>
  );
}

function GroupHeader({ label, note, value, loading, testId }) {
  return (
    <TableRow data-testid={testId} sx={{ bgcolor: "background.neutral" }}>
      <TableCell component="th" scope="rowgroup">
        <Typography variant="subtitle2">{label}</Typography>
        <Typography variant="caption" color="text.secondary">
          <LoadingValue loading={loading}>{note}</LoadingValue>
        </Typography>
      </TableCell>
      <TableCell align="right" sx={{ ...numeric, fontWeight: 600 }}>
        <LoadingValue loading={loading}>{fMoney(value)}</LoadingValue>
      </TableCell>
    </TableRow>
  );
}

export default function StatementFamilies({
  overview,
  statement,
  periodMonthCount,
  showUnused,
  onShowUnusedChange,
  loading,
}) {
  const group = (settlement, serverTotal) => {
    const all = statement.families.filter(
      (family) => family.settlement === settlement,
    );
    return {
      // The server rounds the sum once; the rows are each rounded.
      total:
        typeof serverTotal === "number"
          ? serverTotal
          : all.reduce((sum, family) => sum + family.subtotal, 0),
      rows: all
        .map((family) => ({
          family,
          meters: showUnused ? family.meters : family.listed,
        }))
        .filter((row) => row.meters.length > 0),
    };
  };
  const eligible = group("eligible", overview.eligible_usage_usd);
  const passthrough = group("passthrough", overview.passthrough_usage_usd);
  const unknown = group("unknown");
  const empty =
    eligible.rows.length + passthrough.rows.length + unknown.rows.length === 0;
  const rows = (list) =>
    list.map(({ family, meters }) => (
      <FamilyRows
        key={family.key}
        family={family}
        meters={meters}
        periodMonthCount={periodMonthCount}
        loading={loading}
      />
    ));

  return (
    <Section
      variant="panel"
      title="Usage by family"
      data-testid="statement-families"
      actions={
        statement.hiddenMeters > 0 && (
          <FormControlLabel
            control={
              <Switch
                size="small"
                checked={showUnused}
                onChange={(event) => onShowUnusedChange(event.target.checked)}
              />
            }
            label={
              <Typography variant="caption">Show unused / $0 meters</Typography>
            }
          />
        )
      }
    >
      {empty ? (
        <EmptyState
          icon="solar:pie-chart-2-linear"
          title={statement.hiddenUse ? "No charges" : "No usage yet"}
          description={
            statement.hiddenUse
              ? "Your usage is on meters that cost nothing. Show them with the switch above."
              : "Usage appears here as soon as you start using Future AGI."
          }
          sx={{ py: 6 }}
        />
      ) : (
        <Table size="small">
          {eligible.rows.length > 0 && (
            <TableBody>
              <GroupHeader
                testId="statement-group-eligible"
                label="Eligible usage"
                note={
                  (periodMonthCount === 1 && planMinimumText(overview)) ||
                  "Counts towards a plan minimum"
                }
                value={eligible.total}
                loading={loading}
              />
              {rows(eligible.rows)}
            </TableBody>
          )}
          {passthrough.rows.length > 0 && (
            <TableBody>
              <GroupHeader
                testId="statement-group-passthrough"
                label="Billed at cost"
                note="Vendor charges without a markup. They do not count towards a plan minimum"
                value={passthrough.total}
                loading={loading}
              />
              {rows(passthrough.rows)}
            </TableBody>
          )}
          {unknown.rows.length > 0 && (
            <TableBody>
              <GroupHeader
                testId="statement-group-unknown"
                label="Not in a family yet"
                note="Already counted in the total"
                value={unknown.total}
                loading={loading}
              />
              {rows(unknown.rows)}
            </TableBody>
          )}
        </Table>
      )}
    </Section>
  );
}

const meterPropType = PropTypes.shape({
  key: PropTypes.string,
  display_name: PropTypes.string,
  display_unit: PropTypes.string,
  current_usage: PropTypes.number,
  current_usage_raw: PropTypes.number,
  projected_usage: PropTypes.number,
  free_allowance: PropTypes.number,
  estimated_cost: PropTypes.number,
  tier_breakdown: PropTypes.arrayOf(PropTypes.object),
});
const familyPropType = PropTypes.shape({
  key: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
  description: PropTypes.string,
  settlement: PropTypes.string,
  colorIndex: PropTypes.number,
  subtotal: PropTypes.number,
  meters: PropTypes.arrayOf(meterPropType),
  listed: PropTypes.arrayOf(meterPropType),
});

MeterRates.propTypes = {
  dim: meterPropType.isRequired,
  loading: PropTypes.bool,
};
MeterRow.propTypes = {
  dim: meterPropType.isRequired,
  periodMonthCount: PropTypes.number.isRequired,
  loading: PropTypes.bool,
};
FamilyRows.propTypes = {
  family: familyPropType.isRequired,
  meters: PropTypes.arrayOf(meterPropType).isRequired,
  periodMonthCount: PropTypes.number.isRequired,
  loading: PropTypes.bool,
};
GroupHeader.propTypes = {
  label: PropTypes.string.isRequired,
  note: PropTypes.string,
  value: PropTypes.number.isRequired,
  loading: PropTypes.bool,
  testId: PropTypes.string,
};
StatementFamilies.propTypes = {
  overview: PropTypes.object.isRequired,
  statement: PropTypes.shape({
    families: PropTypes.arrayOf(familyPropType).isRequired,
    hiddenMeters: PropTypes.number.isRequired,
    hiddenUse: PropTypes.bool,
  }).isRequired,
  periodMonthCount: PropTypes.number.isRequired,
  showUnused: PropTypes.bool.isRequired,
  onShowUnusedChange: PropTypes.func.isRequired,
  loading: PropTypes.bool,
};
