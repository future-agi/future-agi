import { useCallback, useRef } from "react";
import { useQuery } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { fDateTime } from "src/utils/format-time";
import { apiPath } from "src/api/contracts/api-surface";
import { topicsKeys } from "src/sections/topics/explore/api/topicsKeys";
import {
  errorMessage,
  errorStatus,
} from "src/sections/topics/explore/api/configApi";

// The All projects Filter panel's fields (E22): the System fields two or
// more of the projects send in the window, each with its values merged
// across them and how many traces carry each.

// A 503 is a read that ran out of time: asking again at once only loads the
// server with the same read.
const NOT_RETRIED = new Set([400, 402, 403, 404, 409, 429, 503]);
const retry = (failures, error) =>
  !NOT_RETRIED.has(errorStatus(error)) && failures < 1;

// Fields kept from an earlier read (`stale`) are asked for again when the page
// next needs them after this long; current ones are kept ten minutes.
const STALE_FIELDS_MS = 30_000;
const FIELDS_MS = 600_000;

/**
 * GET /tracer/topics/org-filter-fields/: `{fields}` over `range`. When the
 * server's read failed, the last fields it read, as `{fields, stale: true,
 * as_of}` (`as_of`: when they were read). For a minute after a failure the
 * server answers without reading; `readAgain`, the panel's Retry, asks it to
 * read all the same. Returns `[query, readAgain]`.
 */
export function useOrgFilterFields(range, enabled = true) {
  const asked = useRef(false);
  const query = useQuery({
    queryKey: topicsKeys.org({ view: "filter-fields", ...range }),
    queryFn: async ({ signal }) => {
      // For the one read Retry starts, not the ones that follow it.
      const params = asked.current ? { ...range, retry: true } : range;
      asked.current = false;
      const response = await axios.get(
        apiPath("/tracer/topics/org-filter-fields/"),
        { params, signal },
      );
      return response?.data?.result ?? null;
    },
    enabled: Boolean(enabled),
    staleTime: ({ state }) =>
      state.data?.stale === true ? STALE_FIELDS_MS : FIELDS_MS,
    retry,
    meta: { errorHandled: true },
  });
  const { refetch } = query;
  const readAgain = useCallback(() => {
    asked.current = true;
    return refetch();
  }, [refetch]);
  return [query, readAgain];
}

// What the panel says when the field list could not be read and the server
// gave no sentence of its own.
export const ORG_FIELDS_FAILED = "Filter fields could not load. Try again.";
// What it says while they are read again, over the fields it still lists.
export const ORG_FIELDS_READING = "Reading the latest values…";

/**
 * The panel's line for a failed field read: the server's own sentence
 * ("Filter fields could not load. Try again."), else the same words. Only
 * the server's error body (`status: false`) carries a sentence for people:
 * a network error, a timeout or a 5xx without one reads as the designed
 * line, not the transport's text ("Network Error"). Null while the read has
 * not failed.
 */
export function orgFieldsError(query) {
  if (!query?.isError) return null;
  const error = query.error;
  const body = error?.response?.data ?? error;
  if (!body || typeof body !== "object" || body.status !== false)
    return ORG_FIELDS_FAILED;
  return errorMessage(error, ORG_FIELDS_FAILED);
}

/**
 * The panel's line for fields kept from an earlier read (`stale`): the list
 * is that read's, so its values and counts may be behind. Null for current
 * fields.
 */
export function orgFieldsStale(result) {
  if (result?.stale !== true) return null;
  const readAt = fDateTime(result.as_of, "MMM d, h:mm a");
  return readAt
    ? `The latest values could not load. These were read on ${readAt}.`
    : "The latest values could not load. These are from an earlier read.";
}

/**
 * What the panel says over the fields it lists, as its `catalog*` props: an
 * earlier read's, or a read's that failed after them, with Retry
 * (`readAgain`). While they are read again the line says that instead, and
 * there is no Retry to press twice: each press would only cancel the read
 * the one before it started.
 */
export function orgFieldsNote(query, readAgain) {
  const text = orgFieldsError(query) ?? orgFieldsStale(query?.data);
  const reading = Boolean(text && query.data && query.isFetching);
  return {
    catalogError: text !== null,
    catalogErrorText: reading ? ORG_FIELDS_READING : text,
    onCatalogRetry: reading ? undefined : readAgain,
  };
}

/**
 * The fields as the filter panel's System properties: a field with listed
 * values offers them as fixed choices, each with its count across the
 * projects; one without (a number, a tag) takes a typed value. A value whose
 * count is an estimate (`approximate`: a large project was read over a
 * sample of its traces) shows it as about that many.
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
            ...(Number.isFinite(item.count) && {
              count: item.count,
              ...(item.approximate === true && { countApprox: true }),
            }),
          })),
        }),
      };
    });
}
