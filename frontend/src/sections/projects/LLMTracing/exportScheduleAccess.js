import { getSafeActionErrorMessage } from "src/utils/errorUtils";

// Scheduled exports are created, changed, removed and tested only by the roles
// the API allows (futureagi/tracer/views/export_schedule.py): an organization
// Owner or Admin, or an Admin of this workspace. Every other role reads them.
export const SCHEDULE_ADMIN_NOTICE =
  "Only an organization Owner or Admin, or an Admin of this workspace, can change scheduled exports.";

// A refusal (403) shows the server's reason; a validation error (400/404/409/
// 422) shows the API's field message through the shared safe-message filter.
// The axios interceptor rejects with the response body spread onto the error;
// a raw Axios error keeps it on `response.data`.
export function refusalMessage(error, fallback) {
  const status = error?.statusCode ?? error?.response?.status;
  const detail = error?.detail ?? error?.response?.data?.detail;
  if (status === 403 && typeof detail === "string" && detail) return detail;
  return getSafeActionErrorMessage(error, fallback);
}

export function requestErrorMessage(error, fallback) {
  const detail = error?.detail;
  return error?.statusCode === 400 && typeof detail === "string" && detail
    ? detail
    : refusalMessage(error, fallback);
}
