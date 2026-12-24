import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Skeleton,
  Stack,
  Typography,
  alpha,
} from "@mui/material";
import { formatUsdCents } from "src/sections/common/format/money";

/** The amount of a change before it is confirmed, or why there is none. */
export default function ExactChargeSummary({ notice = null, ...amount }) {
  if (!notice) return <Amount {...amount} />;
  return (
    <Stack spacing={1}>
      <Alert severity="warning">{notice}</Alert>
      <Amount {...amount} />
    </Stack>
  );
}

function Amount({ charge, isLoading, problem, onAskAgain, every }) {
  if (isLoading) {
    return (
      <Box role="status" aria-label="Asking for the exact amount">
        <Skeleton variant="rounded" height={72} />
      </Box>
    );
  }
  if (!charge) {
    return (
      <Alert
        severity="warning"
        data-testid="exact-charge-problem"
        action={
          <Button color="inherit" size="small" onClick={() => onAskAgain()}>
            Try again
          </Button>
        }
      >
        {problem}
      </Alert>
    );
  }
  const today = Number(charge.estimated_charge_today_usd);
  return (
    <Box
      data-testid="exact-charge"
      sx={{
        borderRadius: 1,
        bgcolor: (theme) => alpha(theme.palette.info.main, 0.06),
        border: (theme) => `1px solid ${alpha(theme.palette.info.main, 0.16)}`,
        p: 1.5,
      }}
    >
      <Stack direction="row" justifyContent="space-between">
        <Typography variant="body2" fontWeight={600}>
          Charged now
        </Typography>
        <Typography
          variant="body2"
          fontWeight={600}
          sx={{ fontVariantNumeric: "tabular-nums" }}
        >
          {formatUsdCents(today)}
        </Typography>
      </Stack>
      {Number(charge.recurring_usd) > 0 && (
        <Stack
          direction="row"
          justifyContent="space-between"
          columnGap={2}
          mt={0.5}
        >
          <Typography variant="body2" color="text.secondary">
            {`After that, every ${every} (list price, before discounts and tax)`}
          </Typography>
          <Typography
            variant="body2"
            color="text.secondary"
            sx={{ fontVariantNumeric: "tabular-nums" }}
          >
            {formatUsdCents(charge.recurring_usd)}
          </Typography>
        </Stack>
      )}
      <Typography variant="caption" color="text.secondary" component="p" mt={1}>
        {today > 0
          ? "Your saved payment method is charged as soon as you confirm."
          : "Nothing is charged when you confirm."}
      </Typography>
    </Box>
  );
}

const amountPropTypes = {
  charge: PropTypes.object,
  isLoading: PropTypes.bool,
  problem: PropTypes.string,
  onAskAgain: PropTypes.func.isRequired,
  every: PropTypes.oneOf(["month", "year"]).isRequired,
};

Amount.propTypes = amountPropTypes;
ExactChargeSummary.propTypes = {
  ...amountPropTypes,
  /** Why the person is asked again, for example a changed amount. */
  notice: PropTypes.string,
};
