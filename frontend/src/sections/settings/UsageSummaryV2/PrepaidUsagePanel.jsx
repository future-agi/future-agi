import PropTypes from "prop-types";
import { Box, Button, Link, Skeleton, Stack, Typography } from "@mui/material";
import Section from "src/components/section";
import { paths } from "src/routes/paths";
import { useCreditStatement } from "../BillingV2/gateway-credits/api";
import { formatAmount, monthLabel } from "../BillingV2/gateway-credits/format";
import { CREDITS_ANCHOR } from "../BillingV2/gateway-credits/links";
import LoadingValue from "./LoadingValue";
import { splitGatewayUsage } from "./gateway-usage";

function Panel({ caption, children }) {
  return (
    <Section
      variant="panel"
      data-testid="prepaid-managed-usage"
      sx={{ borderStyle: "dashed", bgcolor: "background.neutral" }}
    >
      <Stack
        direction="row"
        justifyContent="space-between"
        alignItems="flex-start"
        spacing={2}
      >
        <Box sx={{ minWidth: 0 }}>
          <Typography variant="subtitle2" fontWeight={600}>
            Prepaid Managed Usage
          </Typography>
          <Typography variant="caption" color="text.secondary" display="block">
            Already paid from your credit balance. Not part of the total above
            or of any invoice.
          </Typography>
          <Typography variant="caption" color="text.secondary">
            {caption && `${caption} · `}
            <Link
              href={`${paths.dashboard.settings.billing}#${CREDITS_ANCHOR}`}
              underline="hover"
            >
              Credit activity
            </Link>
          </Typography>
        </Box>
        {children}
      </Stack>
    </Section>
  );
}

Panel.propTypes = { caption: PropTypes.string, children: PropTypes.node };

const Spent = ({ children }) => (
  <Typography
    variant="body2"
    fontWeight={500}
    sx={{ fontVariantNumeric: "tabular-nums", whiteSpace: "nowrap" }}
  >
    {children}
  </Typography>
);

Spent.propTypes = { children: PropTypes.node };

function SpentInMonth({ month, showEmpty }) {
  const statement = useCreditStatement(month, { errorHandled: true });
  const { managedSpend, managedRequests } = splitGatewayUsage(
    statement.data,
    null,
  );
  if (statement.isLoading) {
    return (
      <Panel caption={monthLabel(month)}>
        <Skeleton variant="text" width={64} />
      </Panel>
    );
  }
  // An amount that could not be read is not a zero.
  if (statement.isError || managedSpend === null) {
    return (
      <Panel caption={`Couldn't be loaded for ${monthLabel(month)}`}>
        <Button
          size="small"
          onClick={() => statement.refetch()}
          disabled={statement.isFetching}
        >
          Retry
        </Button>
      </Panel>
    );
  }
  if (managedSpend === 0 && !showEmpty) return null;
  return (
    <Panel
      caption={`${monthLabel(month)}, ${managedRequests.toLocaleString("en-US")} ${managedRequests === 1 ? "request" : "requests"}`}
    >
      <Spent>{`${formatAmount(managedSpend)} spent`}</Spent>
    </Panel>
  );
}

SpentInMonth.propTypes = {
  month: PropTypes.string.isRequired,
  showEmpty: PropTypes.bool,
};

/**
 * What managed models took from the credit balance. It is paid when it is used,
 * so it stands apart from the statement and is in none of its sums. The ledger
 * is asked only for an organization with a wallet; `meter` is the usage reply's
 * own row, should the server send one.
 */
export default function PrepaidUsagePanel({
  wallet,
  month,
  meter,
  showEmpty,
  loading,
}) {
  if (wallet && month)
    return <SpentInMonth month={month} showEmpty={showEmpty} />;
  if (meter) {
    const spent = Number(meter.estimated_cost || meter.current_usage || 0);
    if (!(spent > 0) && !showEmpty) return null;
    return (
      <Panel>
        <Spent>
          <LoadingValue loading={loading}>
            {`${formatAmount(spent)} spent`}
          </LoadingValue>
        </Spent>
      </Panel>
    );
  }
  const everCredited =
    wallet?.enabled === true ||
    Number(wallet?.available_usd) > 0 ||
    Number(wallet?.granted_usd) > 0;
  return everCredited ? <Panel caption="Listed by month" /> : null;
}

PrepaidUsagePanel.propTypes = {
  wallet: PropTypes.object,
  month: PropTypes.string,
  meter: PropTypes.shape({
    estimated_cost: PropTypes.number,
    current_usage: PropTypes.number,
  }),
  showEmpty: PropTypes.bool,
  loading: PropTypes.bool,
};
