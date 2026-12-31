import { formatUtcDate } from "./contractDates";

export const isOneTime = (grant) => grant?.grant_cadence === "one_time";

/** The name of credits that are given once. */
export const oneTimeCreditName = (contract) =>
  contract?.plan_key === "startup" ? "Startup credit" : "One-time credit";

/**
 * "left until Dec 1, 2027". A credit can outlast its contract by some days, so that
 * the last month can still be billed. The contract's end is the one to name then.
 * Without one common end there is no date.
 */
export function leftUntil(grants, contract) {
  const ends = new Set(
    grants.map(
      (grant) =>
        [grant.expires_at, contract?.contract_end_date]
          .filter(Boolean)
          .map((end) => end.slice(0, 10))
          .sort()[0],
    ),
  );
  const [end] = ends;
  return ends.size === 1 && end ? `left until ${formatUtcDate(end)}` : "left";
}
