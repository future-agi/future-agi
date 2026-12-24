import { useReviewPublishers, useReviewReports } from "../api/queries";

// The verification requests nobody has answered.
const REQUESTED = { verification: "requested" };

// How many reports and verification requests wait for a maintainer. The
// reports are the request the Reports page makes, so both share one answer; the
// Publishers page asks for its rows in parts and cannot. Undefined until it has
// arrived.
export function useOpenWork(enabled) {
  const reports = useReviewReports("open", enabled);
  const requests = useReviewPublishers(REQUESTED, enabled);
  return { reports: reports.data?.length, requests: requests.data?.length };
}

// "3 reports and 1 verification request", or "" when nothing waits.
export function openWorkText({ reports, requests }) {
  return [
    reports && `${reports} report${reports === 1 ? "" : "s"}`,
    requests && `${requests} verification request${requests === 1 ? "" : "s"}`,
  ]
    .filter(Boolean)
    .join(" and ");
}
