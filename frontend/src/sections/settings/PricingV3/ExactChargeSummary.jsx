import { useRef } from "react";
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
import { visuallyHidden } from "@mui/utils";
import { formatUsdCents } from "src/sections/common/format/money";

/** The amount of a change before it is confirmed, or why there is none. The box
 * with the amount has the `id`, for the button that confirms it. */
export default function ExactChargeSummary({
  id,
  notice = null,
  charge,
  isChanged = false,
  isLoading,
  problem,
  onAskAgain,
  onShowChanged,
  every,
  nextOn = null,
}) {
  const box = useRef(null);
  // The button that was pressed goes away: the focus stays in the window, on
  // what the person asked for.
  const press = (action) => () => {
    box.current?.focus();
    action();
  };
  return (
    <Stack spacing={notice || problem || isChanged ? 1 : 0}>
      {notice && <Alert severity="warning">{notice}</Alert>}
      {isChanged && (
        <Alert
          severity="warning"
          data-testid="exact-charge-changed"
          action={
            <Button color="inherit" size="small" onClick={press(onShowChanged)}>
              Show the new amount
            </Button>
          }
        >
          The amount has changed since you looked at it. Please look at the new
          amount before you confirm.
        </Alert>
      )}
      {problem && (
        <Alert
          severity="warning"
          data-testid="exact-charge-problem"
          action={
            <Button color="inherit" size="small" onClick={press(onAskAgain)}>
              Try again
            </Button>
          }
        >
          {problem}
        </Alert>
      )}
      {/* Always there, so that a screen reader says the amount when it comes. */}
      <Box
        id={id}
        ref={box}
        role="status"
        tabIndex={-1}
        sx={{ outline: "none" }}
      >
        {isLoading && (
          <>
            <Skeleton variant="rounded" height={72} />
            <span style={visuallyHidden}>Asking for the exact amount</span>
          </>
        )}
        {charge && <Amount charge={charge} every={every} nextOn={nextOn} />}
      </Box>
    </Stack>
  );
}

function Amount({ charge, every, nextOn }) {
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
            {nextOn
              ? `On ${nextOn}, then every ${every} (list price, before discounts, credit and tax)`
              : `After that, every ${every} (list price, before discounts and tax)`}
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

const everyPropType = PropTypes.oneOf(["month", "year"]).isRequired;
/** The day of the next payment, when it is not one `every` from now. */
const nextOnPropType = PropTypes.string;

Amount.propTypes = {
  charge: PropTypes.object.isRequired,
  every: everyPropType,
  nextOn: nextOnPropType,
};
ExactChargeSummary.propTypes = {
  id: PropTypes.string,
  /** Why the person is asked again, for example a changed amount. */
  notice: PropTypes.string,
  charge: PropTypes.object,
  /** Asking again by itself found another amount than the one on the screen. */
  isChanged: PropTypes.bool,
  isLoading: PropTypes.bool,
  problem: PropTypes.string,
  onAskAgain: PropTypes.func.isRequired,
  onShowChanged: PropTypes.func.isRequired,
  every: everyPropType,
  nextOn: nextOnPropType,
};
