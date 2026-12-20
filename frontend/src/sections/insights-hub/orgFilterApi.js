import { useCallback, useMemo } from "react";
import { useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import axios from "src/utils/axios";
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

// What the panel says when the field list could not be read and the server
// gave no sentence of its own.
export const ORG_FIELDS_FAILED = "Filter fields could not load. Try again.";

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

// All projects' applied filters live in the page's URL, as the panel's rows
// (JSON), so a reload or a shared link opens the same filtered page.
export const ORG_FILTERS_PARAM = "org_filters";

function isRow(row) {
  return Boolean(row) && typeof row === "object" && !Array.isArray(row);
}

/** The panel rows a `?org_filters=` value holds; [] when none or unreadable. */
export function readOrgFilterRows(raw) {
  if (!raw) return [];
  try {
    const rows = JSON.parse(raw);
    return Array.isArray(rows) ? rows.filter(isRow) : [];
  } catch {
    return [];
  }
}

/**
 * `[rows, setRows]` for All projects' filters, kept in the URL
 * (ORG_FILTERS_PARAM): setting none removes the param. Each change replaces
 * the history entry, so Back leaves the page rather than stepping through
 * filter edits.
 */
export function useOrgFilterRows() {
  const [params, setParams] = useSearchParams();
  const raw = params.get(ORG_FILTERS_PARAM);
  const rows = useMemo(() => readOrgFilterRows(raw), [raw]);
  const setRows = useCallback(
    (next) =>
      setParams(
        (prev) => {
          const updated = new URLSearchParams(prev);
          if (Array.isArray(next) && next.length) {
            updated.set(ORG_FILTERS_PARAM, JSON.stringify(next));
          } else {
            updated.delete(ORG_FILTERS_PARAM);
          }
          return updated;
        },
        { replace: true },
      ),
    [setParams],
  );
  return [rows, setRows];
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
