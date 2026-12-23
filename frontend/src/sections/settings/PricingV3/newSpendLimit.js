import { enqueueSnackbar } from "notistack";
import { fCurrency } from "src/utils/format-number";

// A plan or add-on change can set a new default for the monthly spend limit.
// The server says so in its reply; without this the customer finds out only
// when usage is paused, or never. A limit they chose themselves is kept.
export function announceNewSpendLimit(result) {
  const limit = result?.spend_limit;
  const cap = Number(limit?.hard_cap_usd);
  if (limit?.applied_default !== true || !(cap > 0)) return;
  enqueueSnackbar(
    `Your monthly spend limit is now ${fCurrency(cap)}. You can change it on the Billing page.`,
    { variant: "info", autoHideDuration: 12_000 },
  );
}
