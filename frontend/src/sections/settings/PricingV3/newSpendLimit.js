import { enqueueSnackbar } from "notistack";
import { fCurrency } from "src/utils/format-number";

const sayNewLimit = (cap, before) => {
  const old = Number(before);
  const was = old > 0 && old !== cap ? ` It was ${fCurrency(old)} before.` : "";
  enqueueSnackbar(
    `Your monthly spend limit is now ${fCurrency(cap)}.${was} You can change it on the Billing page.`,
    { variant: "info", autoHideDuration: 12_000 },
  );
};

// A plan or add-on change can set a new default for the monthly spend limit.
// The server says so in its reply; without this the customer finds out only
// when usage is paused, or never. A limit they chose themselves is kept.
// True when it was said.
export function announceNewSpendLimit(result, before) {
  const limit = result?.spend_limit;
  const cap = Number(limit?.hard_cap_usd);
  if (limit?.applied_default !== true || !(cap > 0)) return false;
  sayNewLimit(cap, before);
  return true;
}

// After the card page the reply seldom names it: Stripe's notice has usually
// changed the plan before the page asks. The limits before and after tell.
// True when it was said.
export function announceChangedSpendLimit(before, after) {
  const cap = Number(after);
  if (before === undefined || !(cap > 0) || cap === Number(before)) {
    return false;
  }
  sayNewLimit(cap, before);
  return true;
}
