import { useEffect, useMemo } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { useDeploymentsApi } from "../api/DeploymentsApiContext";
import { deploymentKeys, useScope } from "../api/queries";
import { lastFailureOf } from "./deploymentStatus";
import { isBusy } from "./format";
import { isRateLimited, rateLimitDelay } from "./rateLimit";

// Each read is one of the sign-ins a person has per minute for all Omega pages
// (rateLimit.js): the pace of the list, a few rows each time, and no more tries
// than this for a row whose change cannot be read. One without an answer after
// LIMIT_MS holds up the others no longer.
const PACE_MS = 3_000;
const LIMIT_MS = 6_000;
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

/**
 * Whether a name was read for the change the row speaks of now. A pause and the
 * start after it are both "deploying", and any two failures are both "failed":
 * the server's sentence tells them apart. Two changes can fail with the same
 * sentence, so a row that failed must not have been written since either.
 */
const isSame = (name, row) =>
  name?.status === row.status &&
  name.message === row.message &&
  (isBusy(row.status) || name.updatedAt === row.updatedAt);

const isSettled = (name, row) =>
  isSame(name, row) && (Boolean(name.action) || name.tries >= TRIES);

const nextTries = (name, row) => (isSame(name, row) ? name.tries + 1 : 1);

const answered = (reading) => {
  let timer;
  const late = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error("No answer")), LIMIT_MS);
  });
  return Promise.race([reading, late]).finally(() => clearTimeout(timer));
};

/** What is known of a row after one more read. */
async function readName(api, row, name) {
  let operation = null;
  try {
    const answer = await answered(api.get(row.id));
    // An answer about another change than the row's is none.
    if (isBusy(row.status) || answer.status === row.status)
      operation = answer.operation;
  } catch (error) {
    if (isRateLimited(error)) throw error;
  }
  const { status, message, updatedAt } = row;
  return {
    status,
    message,
    updatedAt,
    // Only these two are kept: a reply may carry more than a list may hold.
    action: operation?.action ?? null,
    endedAt: operation?.endedAt,
    tries: nextTries(name, row),
  };
}

const pace = ({ state }) =>
  isRateLimited(state.error)
    ? rateLimitDelay(state.error, state.fetchFailureCount, PACE_MS)
    : PACE_MS;

/**
 * The answer of the list, where such a row comes with its change (`operation`),
 * read from the deployment itself, and again when the row speaks of another
 * change. So the list uses the same words as the page. Without that answer the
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
      // Each answer is shown when it comes, whatever becomes of the others.
      const reads = await Promise.allSettled(
        due.map(async (row) => {
          const name = await readName(api, row, known(row.id));
          client.setQueryData(queryKey, (names) => ({
            ...names,
            [row.id]: name,
          }));
        }),
      );
      const refused = reads.find(({ status }) => status === "rejected");
      if (refused) throw refused.reason;
      return client.getQueryData(queryKey) ?? {};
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
    return data?.map((row) => {
      const name = names[row.id];
      if (!open.has(row) || !isSame(name, row) || !name.action) return row;
      const { action, endedAt } = name;
      return { ...row, operation: { action, endedAt } };
    });
  }, [data, rows, names]);
  return { ...list, data: named };
}
