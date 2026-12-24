import { useQuery } from "@tanstack/react-query";
import axios from "src/utils/axios";

const NO_AMOUNT =
  "The exact amount cannot be shown right now, so this cannot be confirmed. Nothing has been charged. Please try again in a few minutes.";

/** Only an amount from Stripe is the amount that will be charged. The server's
 * own estimate can say "no charge" for a change that is invoiced at once. */
export const isExactCharge = (preview) =>
  preview?.preview_source === "stripe" &&
  preview.estimated_charge_today_usd != null &&
  Number.isFinite(Number(preview.estimated_charge_today_usd));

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

/** Asks the server what a change costs today. The answer is never kept: each
 * time the window opens the amount is asked for again. */
export function useExactCharge({ url, request, enabled }) {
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
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    // The window itself says what went wrong.
    meta: { errorHandled: true },
  });
  const isLoading = query.isFetching;
  const charge =
    !isLoading && !query.isError && isExactCharge(query.data)
      ? query.data
      : null;
  return {
    charge,
    isLoading,
    problem:
      isLoading || charge ? null : refusalReason(query.error) || NO_AMOUNT,
    askAgain: query.refetch,
  };
}
