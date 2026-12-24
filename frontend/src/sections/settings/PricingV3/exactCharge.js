import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import axios from "src/utils/axios";

// Does not say that nothing was charged: an earlier yes may have been, although
// its answer got lost.
const NO_AMOUNT =
  "The exact amount cannot be shown right now, so this cannot be confirmed. Please try again in a few minutes.";

/** After a yes without an answer, or with a failure of the server. */
export const OUTCOME_UNKNOWN =
  "It is not known whether the payment went through. Please check whether your plan has this add-on before you confirm again.";

/** Only an amount from Stripe is the amount that will be charged. The server's
 * own estimate can say "no charge" for a change that is invoiced at once. */
export const isExactCharge = (preview) =>
  preview?.preview_source === "stripe" &&
  preview.estimated_charge_today_usd != null &&
  Number.isFinite(Number(preview.estimated_charge_today_usd));

/** What the yes sends back, so that the server charges exactly the amount that
 * was shown, or nothing. Null when the answer cannot be sent back, or when the
 * dollars on the screen are not the amount that would be sent. */
export function agreedCharge(preview) {
  if (!isExactCharge(preview)) return null;
  const { amount_due_cents: cents, currency, proration_date: date } = preview;
  const shown = Math.round(Number(preview.estimated_charge_today_usd) * 100);
  // A credit is shown as no charge.
  const same = Number.isInteger(cents) && Math.max(cents, 0) === shown;
  if (!same || currency !== "usd" || !Number.isInteger(date)) return null;
  return {
    agreed_amount_cents: cents,
    agreed_currency: currency,
    proration_date: date,
  };
}

/** The server looked at the request and said no, so nothing was done. Without
 * an answer, or after a failure of the server, nobody can say that. */
export function isRefusal(err) {
  const status = err?.statusCode ?? err?.response?.status;
  return status >= 400 && status < 500;
}

/** The server's own words for a refusal, at the top level of the error that
 * src/utils/axios rejects with. "Not found" explains nothing to a person. */
export function refusalReason(err) {
  const status = err?.statusCode ?? err?.response?.status;
  if (!isRefusal(err) || status === 404) return null;
  const reason = err?.result ?? err?.response?.data?.result;
  return typeof reason === "string" && reason.trim() ? reason : null;
}

/** How long an amount stays on the screen: a price can change and a billing
 * period can end while the window is open. */
export const ASK_AGAIN_AFTER_MS = 3 * 60 * 1000;

/** Asks the server what a change costs today. The answer is never kept: each
 * time the window opens the amount is asked for again, also when the window
 * stays open or the person comes back to it later. `accepts` says which answers
 * are good enough to be confirmed.
 *
 * When asking again by itself finds another amount, `isChanged` is true and
 * there is no `charge` until the person asks to see it with `showChanged`: a
 * yes must not land on an amount that was swapped in the same moment. */
export function useExactCharge({
  url,
  request,
  enabled,
  accepts = isExactCharge,
}) {
  const [seen, setSeen] = useState(null);
  const query = useQuery({
    queryKey: ["v2-exact-charge", url, request],
    queryFn: async () => {
      const res = await axios.post(url, request);
      return res?.data?.result ?? null;
    },
    enabled: Boolean(enabled && url),
    retry: false,
    staleTime: 0,
    gcTime: 0,
    // Without a connection the question fails, and the last answer does not
    // stand in for it.
    networkMode: "always",
    refetchInterval: ({ state }) =>
      state.status === "success" ? ASK_AGAIN_AFTER_MS : false,
    refetchOnWindowFocus: ({ state }) =>
      state.status === "success" &&
      Date.now() - state.dataUpdatedAt >= ASK_AGAIN_AFTER_MS,
    refetchOnReconnect: false,
    // The window itself says what went wrong.
    meta: { errorHandled: true },
  });
  const isLoading = query.isFetching;
  const found =
    enabled && !isLoading && !query.isError && accepts(query.data)
      ? query.data
      : null;
  const amount = found && Number(found.estimated_charge_today_usd);
  const isChanged = found !== null && seen !== null && amount !== seen;
  useEffect(() => {
    if (!enabled) setSeen(null);
    else if (amount !== null) setSeen((before) => before ?? amount);
  }, [enabled, amount]);
  return {
    charge: isChanged ? null : found,
    isChanged,
    showChanged: () => setSeen(amount),
    isLoading,
    problem:
      isLoading || found ? null : refusalReason(query.error) || NO_AMOUNT,
    askAgain: () => {
      setSeen(null);
      return query.refetch();
    },
  };
}
