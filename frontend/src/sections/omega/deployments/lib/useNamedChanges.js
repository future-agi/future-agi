import { useEffect, useMemo } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { useDeploymentsApi } from "../api/DeploymentsApiContext";
import { deploymentKeys, useScope } from "../api/queries";
import { lastFailureOf } from "./deploymentStatus";
import { isBusy } from "./format";
import { isRateLimited, rateLimitDelay } from "./rateLimit";

// Each read is one of the sign-ins a person has per minute for all Omega pages
// (rateLimit.js): the pace of the list, a few rows each time, and no more tries
// than this for a row whose change cannot be read.
const PACE_MS = 3_000;
const AT_ONCE = 3;
const TRIES = 3;

/**
 * Whether a row leaves open which change it speaks of, a running one or one
 * that failed. A new version has a higher number than the live one. A restart,
 * a new token, a pause, a start again, a rollback and a push to a registry all
 * look the same in a row. A stopped one is only "Stopped".
 */
const isUnnamed = (row) =>
  !row.stopped &&
  row.liveRevision >= row.revision &&
  (isBusy(row.status) || lastFailureOf(row) !== null);

/** A running change keeps its name while it goes on, and when it has failed. */
const fits = (name, row) =>
  name.action && (isBusy(name.status) || name.status === row.status);

const isSettled = (name, row) =>
  name?.status === row.status && (name.action || name.tries >= TRIES);

const nextTries = (name, row) =>
  name?.status === row.status ? name.tries + 1 : 1;

/** What is known of a row after one more read. */
async function readName(api, row, name) {
  let action = null;
  try {
    const { status, operation } = await api.get(row.id);
    // Only the word is kept: a reply may carry more than a list may hold. An
    // answer about another change than the row's is none.
    if (isBusy(row.status) || status === row.status)
      action = operation?.action ?? null;
  } catch (error) {
    if (isRateLimited(error)) throw error;
  }
  return { status: row.status, action, tries: nextTries(name, row) };
}

const pace = ({ state }) =>
  isRateLimited(state.error)
    ? rateLimitDelay(state.error, state.fetchFailureCount, PACE_MS)
    : PACE_MS;

/**
 * The answer of the list, where such a row comes with its change (`operation`),
 * read once from the deployment itself, and again when the status of the row
 * changes. So the list uses the same words as the page. Without that answer the
 * row keeps its own, vaguer word.
 */
export function useNamedChanges(list) {
  const api = useDeploymentsApi();
  const scope = useScope();
  const client = useQueryClient();
  const { data } = list;
  const rows = useMemo(() => (data ?? []).filter(isUnnamed), [data]);
  const queryKey = useMemo(
    () => [...deploymentKeys.all(scope), "changes"],
    [scope],
  );
  const known = (id) => client.getQueryData(queryKey)?.[id];
  const isDue = (row) => !isSettled(known(row.id), row);

  const { data: names } = useQuery({
    queryKey,
    queryFn: async () => {
      const due = rows
        .filter(isDue)
        .sort((a, b) => nextTries(known(a.id), a) - nextTries(known(b.id), b))
        .slice(0, AT_ONCE);
      const read = await Promise.all(
        due.map(async (row) => [
          row.id,
          await readName(api, row, known(row.id)),
        ]),
      );
      return { ...client.getQueryData(queryKey), ...Object.fromEntries(read) };
    },
    enabled: rows.some(isDue),
    refetchInterval: pace,
    retry: false,
    staleTime: 0,
    gcTime: 0,
  });

  // The next change of a deployment must not start with the name of this one.
  useEffect(() => {
    const open = new Set(rows.map(({ id }) => id));
    const kept = Object.entries(names ?? {}).filter(([id]) => open.has(id));
    if (names && kept.length < Object.keys(names).length)
      client.setQueryData(queryKey, Object.fromEntries(kept));
  }, [client, queryKey, rows, names]);

  const named = useMemo(() => {
    if (!names) return data;
    const open = new Set(rows);
    return data?.map((row) =>
      open.has(row) && names[row.id] && fits(names[row.id], row)
        ? { ...row, operation: { action: names[row.id].action } }
        : row,
    );
  }, [data, rows, names]);
  return { ...list, data: named };
}
