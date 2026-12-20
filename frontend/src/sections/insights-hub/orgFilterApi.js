import { useQuery } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { topicsKeys } from "src/sections/topics/explore/api/topicsKeys";
import { errorStatus } from "src/sections/topics/explore/api/configApi";

// The All projects Filter panel's fields (E22): the System fields two or
// more of the projects send in the window, each with its values merged
// across them and how many traces carry each.

// A 503 is a read that ran out of time: asking again at once only loads the
// server with the same read.
const NOT_RETRIED = new Set([400, 402, 403, 404, 409, 429, 503]);
const retry = (failures, error) =>
  !NOT_RETRIED.has(errorStatus(error)) && failures < 1;

/** GET /tracer/topics/org-filter-fields/: `{fields}` over `range`. */
export function useOrgFilterFields(range, enabled = true) {
  return useQuery({
    queryKey: topicsKeys.org({ view: "filter-fields", ...range }),
    queryFn: async ({ signal }) => {
      const response = await axios.get(
        apiPath("/tracer/topics/org-filter-fields/"),
        { params: range, signal },
      );
      return response?.data?.result ?? null;
    },
    enabled: Boolean(enabled),
    staleTime: 600_000,
    retry,
    meta: { errorHandled: true },
  });
}

/**
 * The fields as the filter panel's System properties: a field with listed
 * values offers them as fixed choices, each with its count across the
 * projects; one without (a number, a tag) takes a typed value.
 */
export function orgFilterProperties(fields) {
  return (fields ?? [])
    .filter((field) => field?.column_id && field?.label)
    .map((field) => {
      const values = (field.values ?? []).filter(
        (item) => item && item.v != null && item.v !== "",
      );
      return {
        id: field.column_id,
        name: field.label,
        category: "system",
        type: field.type === "number" ? "number" : "string",
        ...(values.length && {
          choices: values.map((item) => ({
            value: item.v,
            label: String(item.v),
            ...(Number.isFinite(item.count) && { count: item.count }),
          })),
        }),
      };
    });
}
