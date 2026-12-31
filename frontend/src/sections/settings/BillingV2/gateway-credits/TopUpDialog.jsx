import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import Stack from "@mui/material/Stack";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { ClosableDialog } from "src/components/custom-dialog";
import { usePlansAndAddons } from "src/hooks/use-plans-and-addons";

import { rangeError, rangeText } from "../amountRange";
import { useStartCheckout } from "./api";
import { checkoutUrls } from "./links";

// Quick amounts; the Amount field below is the custom amount.
const PRESET_AMOUNTS = [25, 50, 100, 250];

// The server names its own field, or a code, for an amount it does not take.
const isAmountRefusal = (err, message) =>
  (err?.code ?? err?.response?.data?.code) === "topup_amount_out_of_range" ||
  /^amount_usd\b|outside the allowed range/i.test(message);

// Buy AI Gateway credit through the existing checkout endpoint
// (managed-credits/checkout/), then continue on the payment page.
export default function TopUpDialog({ open, onClose, minTopup }) {
  const titleId = useId();
  const [amount, setAmount] = useState(String(minTopup ?? ""));
  const [error, setError] = useState("");
  const checkout = useStartCheckout();
  // The credit summary names only the minimum; the price list has the maximum.
  const { data: catalog } = usePlansAndAddons(open, { errorHandled: true });
  const range = {
    min: minTopup,
    max: catalog?.pricing_v2?.credits?.custom_max_usd,
  };

  const submit = (event) => {
    event.preventDefault();
    const problem = rangeError(amount, range, "A top-up must be");
    if (problem) {
      setError(problem);
      return;
    }
    setError("");
    checkout.mutate(
      {
        // A number, as the checkout contract publishes it (BILLING-CONTRACT-1).
        amount_usd: Math.round(Number(amount) * 100) / 100,
        ...checkoutUrls(window.location.origin),
      },
      {
        onSuccess: (res) => {
          const url = res.data?.result?.checkout_url;
          if (url) window.location.assign(url);
          else setError("The payment page could not be opened. Try again.");
        },
        onError: (err) => {
          const status = err?.statusCode ?? err?.response?.status ?? err?.status;
          const serverMessage =
            typeof err?.result === "string"
              ? err.result
              : err?.result?.message ||
                (typeof err?.error === "string" ? err.error : "") ||
                (typeof err?.response?.data?.result === "string"
                  ? err.response.data.result
                  : err?.response?.data?.result?.message || "");
          if (isAmountRefusal(err, serverMessage)) {
            setError(
              range.max
                ? `This amount can't be charged. ${rangeText(range)}`
                : "This amount can't be charged. Try another amount.",
            );
            return;
          }
          const fallback =
            status && status >= 500
              ? "Credit purchase is not available right now. Nothing was charged."
              : "Could not start checkout. Nothing was charged.";
          setError(serverMessage || fallback);
        },
      },
    );
  };

  return (
    <ClosableDialog
      open={open}
      onClose={onClose}
      aria-labelledby={titleId}
      fullWidth
      maxWidth="xs"
      PaperProps={{ component: "form", onSubmit: submit, noValidate: true }}
    >
      <DialogTitle id={titleId}>Add credits</DialogTitle>
      <DialogContent>
        <Typography typography="s1" color="text.secondary" sx={{ mb: 2 }}>
          Credits pay for Future AGI models through the AI Gateway, and for
          platform usage above your monthly commitment when the month closes.
          Select Continue to payment to request a checkout page.
        </Typography>
        <Stack
          direction="row"
          spacing={1}
          flexWrap="wrap"
          useFlexGap
          sx={{ mb: 2 }}
          role="group"
          aria-label="Quick amounts"
        >
          {PRESET_AMOUNTS.filter((v) => v >= Number(minTopup || 0)).map(
            (v) => {
              const selected = Number(amount) === v;
              return (
                <Chip
                  key={v}
                  label={`$${v}`}
                  clickable
                  color={selected ? "primary" : "default"}
                  variant={selected ? "filled" : "outlined"}
                  aria-pressed={selected}
                  onClick={() => {
                    setAmount(String(v));
                    setError("");
                  }}
                  sx={{ fontVariantNumeric: "tabular-nums", minWidth: 56 }}
                />
              );
            },
          )}
        </Stack>
        <TextField
          autoFocus
          fullWidth
          size="small"
          type="number"
          label="Amount (USD)"
          placeholder="Custom amount"
          value={amount}
          onChange={(event) => setAmount(event.target.value)}
          inputProps={{ min: range.min, max: range.max, step: "0.01" }}
          error={!!error}
          helperText={error || rangeText(range)}
        />
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose}>Cancel</Button>
        <Button
          type="submit"
          variant="contained"
          color="primary"
          disabled={checkout.isPending}
        >
          Continue to payment
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
}

TopUpDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  minTopup: PropTypes.number,
};
