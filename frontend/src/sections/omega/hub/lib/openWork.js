import { useReviewPublishers, useReviewReports } from "../api/queries";

// The verification requests nobody has answered, as the Publishers page asks
// for them when it opens.
const REQUESTED = { verification: "requested" };

// How many reports and verification requests wait for a maintainer. Each is
// the same request its own page makes, so a page and its tab's number share
// one answer. Undefined until it has arrived.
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
