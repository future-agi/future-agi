import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";
import Section from "src/components/section";
import LoadingValue from "./LoadingValue";
import {
  hasStatementTotals,
  periodDue,
  statementLines,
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

/** The lines that lead to the total. `months` names a range of them. */
export function StatementTotalLines({ overview, months, loading }) {
  const { total } = periodDue(overview);
  return (
    <Box data-testid="statement-totals">
      {statementLines(overview, { oneMonth: !months }).map((line) => (
        <Line
          key={line.key}
          testId={`statement-total-${line.key}`}
          label={line.label}
          note={line.note}
          value={line.value}
          loading={loading}
        />
      ))}
      {total !== null && (
        <Line
          testId="statement-total-due"
          label={months ? `Total, ${months}` : "Estimated current period total"}
          value={total}
          strong
          loading={loading}
        />
      )}
    </Box>
  );
}

const overviewPropType = PropTypes.shape({
  eligible_usage_usd: PropTypes.number,
  passthrough_usage_usd: PropTypes.number,
  credits_applied: PropTypes.number,
  plan_minimum_usd: PropTypes.number,
  platform_fee: PropTypes.number,
  total_with_platform: PropTypes.number,
  total: PropTypes.number,
});

StatementTotalLines.propTypes = {
  overview: overviewPropType.isRequired,
  months: PropTypes.string,
  loading: PropTypes.bool,
};

export default function StatementTotals({ overview, months, loading }) {
  if (!hasStatementTotals(overview)) return null;
  return (
    <Section variant="panel" title="How the total adds up">
      <StatementTotalLines
        overview={overview}
        months={months}
        loading={loading}
      />
    </Section>
  );
}

StatementTotals.propTypes = {
  overview: overviewPropType,
  months: PropTypes.string,
  loading: PropTypes.bool,
};
