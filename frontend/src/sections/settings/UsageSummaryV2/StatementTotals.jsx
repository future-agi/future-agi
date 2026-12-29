import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";
import Section from "src/components/section";
import LoadingValue from "./LoadingValue";
import {
  appliedCredits,
  hasStatementTotals,
  number,
  planMinimumText,
} from "./statement-figures";
import { fMoney } from "./usage-pricing";

function Line({ label, note, value, strong, loading, testId }) {
  return (
    <Stack
      direction="row"
      justifyContent="space-between"
      alignItems="flex-start"
      spacing={2}
      data-testid={testId}
      sx={{
        py: 1,
        borderTop: strong ? "1px solid" : undefined,
        borderColor: "divider",
      }}
    >
      <Box sx={{ minWidth: 0 }}>
        <Typography variant="body2" fontWeight={strong ? 600 : 400}>
          {label}
        </Typography>
        {note && (
          <Typography variant="caption" color="text.secondary">
            <LoadingValue loading={loading}>{note}</LoadingValue>
          </Typography>
        )}
      </Box>
      <Typography
        variant="body2"
        fontWeight={strong ? 600 : 500}
        color={value < 0 ? "success.main" : "text.primary"}
        sx={{ fontVariantNumeric: "tabular-nums", whiteSpace: "nowrap" }}
      >
        <LoadingValue loading={loading}>
          {`${value < 0 ? "-" : ""}${fMoney(Math.abs(value))}`}
        </LoadingValue>
      </Typography>
    </Stack>
  );
}

Line.propTypes = {
  label: PropTypes.string.isRequired,
  note: PropTypes.string,
  value: PropTypes.number.isRequired,
  strong: PropTypes.bool,
  loading: PropTypes.bool,
  testId: PropTypes.string,
};

/**
 * The lines that lead to the total. The plan minimum is that of one month, so
 * nothing is said about it for a range of months.
 */
export function StatementTotalLines({ overview, oneMonth = true, loading }) {
  const { scoped, balance, credits } = appliedCredits(overview);
  const passthrough = number(overview.passthrough_usage_usd);
  const total = overview.total_with_platform ?? overview.total;
  return (
    <Box data-testid="statement-totals">
      <Line
        testId="statement-total-eligible"
        label="Eligible usage"
        note={oneMonth ? planMinimumText(overview) : undefined}
        value={number(overview.eligible_usage_usd)}
        loading={loading}
      />
      {passthrough > 0 && (
        <Line
          testId="statement-total-passthrough"
          label="Vendor pass-through"
          note="Billed at cost. Does not count towards the plan minimum"
          value={passthrough}
          loading={loading}
        />
      )}
      {scoped > 0 && (
        <Line
          testId="statement-total-monthly-credits"
          label="Plan and contract credits"
          value={-scoped}
          loading={loading}
        />
      )}
      {balance > 0 && (
        <Line
          testId="statement-total-balance-credits"
          label="Paid from credit balance"
          value={-balance}
          loading={loading}
        />
      )}
      {scoped <= 0 && balance <= 0 && credits > 0 && (
        <Line label="Credits applied" value={-credits} loading={loading} />
      )}
      <Line
        testId="statement-total-fees"
        label="Plan & add-on fees"
        note={
          oneMonth && number(overview.unconsumed_minimum_usd) > 0
            ? `Includes ${fMoney(overview.unconsumed_minimum_usd)} of the plan minimum that usage has not covered`
            : undefined
        }
        value={number(overview.platform_fee)}
        loading={loading}
      />
      {total != null && (
        <Line
          testId="statement-total-due"
          label="Total before tax"
          value={number(total)}
          strong
          loading={loading}
        />
      )}
    </Box>
  );
}

const overviewPropType = PropTypes.shape({
  eligible_usage_usd: PropTypes.number,
  net_eligible_usage_usd: PropTypes.number,
  net_passthrough_usage_usd: PropTypes.number,
  passthrough_usage_usd: PropTypes.number,
  credits_applied: PropTypes.number,
  scoped_credits_applied_usd: PropTypes.number,
  wallet_credits_applied_usd: PropTypes.number,
  plan_minimum_usd: PropTypes.number,
  unconsumed_minimum_usd: PropTypes.number,
  platform_fee: PropTypes.number,
  total_with_platform: PropTypes.number,
  total: PropTypes.number,
});

StatementTotalLines.propTypes = {
  overview: overviewPropType.isRequired,
  oneMonth: PropTypes.bool,
  loading: PropTypes.bool,
};

export default function StatementTotals({ overview, oneMonth, loading }) {
  if (!hasStatementTotals(overview)) return null;
  return (
    <Section variant="panel" title="How the total adds up">
      <StatementTotalLines
        overview={overview}
        oneMonth={oneMonth}
        loading={loading}
      />
    </Section>
  );
}

StatementTotals.propTypes = {
  overview: overviewPropType,
  oneMonth: PropTypes.bool,
  loading: PropTypes.bool,
};
