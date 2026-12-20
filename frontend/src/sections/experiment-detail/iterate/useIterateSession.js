import { useEffect, useRef, useState } from "react";
import {
  codeSessionKey,
  useCodeSession,
  useCodeSessionAction,
} from "src/api/develop/r2";
import {
  readSessionOrgId,
  readSessionWorkspace,
} from "src/contexts/WorkspaceContext";
import { enqueueSnackbar } from "src/components/snackbar";
import { useIterateStore } from "./iterateStore";

const tenantKey = () =>
  JSON.stringify([readSessionOrgId(), readSessionWorkspace().id]);

// The server deliberately accepts only this draft, not the dock's local
// navigation, agent edits, version names or run-progress bookkeeping.
export function sessionDraft(draft) {
  const result = {};
  for (const key of [
    "scope",
    "rows",
    "messages",
    "trials",
    "carryOver",
    "quickTest",
    "tab",
  ]) {
    if (draft?.[key] != null) result[key] = draft[key];
  }
  if (draft?.model) {
    result.model = {};
    for (const key of ["id", "temperature", "maxTokens"]) {
      if (draft.model[key] != null) result.model[key] = draft.model[key];
    }
  }
  return result;
}

/** Hydrate once before editing, then serialize debounced writes per mount. */
export default function useIterateSession({ parent, draft, opened, canEdit }) {
  const experimentId = parent?.experiment_id;
  const runId = parent?.run_id;
  // Agent drafts have a different shape and are not supported by this API.
  const enabled = Boolean(
    opened && experimentId && runId && parent?.config?.prompt,
  );
  const tenant = tenantKey();
  const key = JSON.stringify([tenant, experimentId, runId, enabled]);
  const session = useRef(null);
  const [hydrated, setHydrated] = useState(null);
  const read = useCodeSession(
    { experimentId, runId },
    {
      enabled,
      queryKey: [...codeSessionKey(experimentId, runId), "iterate", tenant],
      refetchOnMount: "always",
      refetchOnWindowFocus: false,
      retry: false,
    },
  );
  const { mutateAsync } = useCodeSessionAction();

  useEffect(() => {
    const previous = useIterateStore.getState().draftOwners[runId];
    const sameScope =
      previous?.tenant === tenant && previous?.experimentId === experimentId;
    const current = {
      key,
      tenant,
      experimentId,
      last: sameScope ? previous.last : null,
      writes: sameScope ? previous.writes : Promise.resolve(),
    };
    session.current = current;
    if (enabled) {
      useIterateStore.setState((state) => ({
        drafts:
          previous && !sameScope
            ? { ...state.drafts, [runId]: {} }
            : state.drafts,
        draftOwners: { ...state.draftOwners, [runId]: current },
      }));
    }
    return () => {
      if (session.current === current) session.current = null;
    };
  }, [key, tenant, experimentId, runId, enabled]);

  useEffect(() => {
    const current = session.current;
    if (!enabled || !current || current.loaded || read.isFetching) return;
    if (
      tenantKey() !== tenant ||
      !useIterateStore.getState().opened ||
      useIterateStore.getState().draftOwners[runId] !== current
    )
      return;
    if (read.isError) {
      if (current.failed) return;
      current.failed = true;
      enqueueSnackbar(
        "Couldn't load the saved draft. Changes won't be saved until you reopen the dock.",
        {
          variant: "warning",
        },
      );
      return;
    }
    const saved = read.data;
    if (saved?.experiment_id !== experimentId || saved?.run_id !== runId)
      return;
    const local = useIterateStore.getState().drafts[runId] ?? {};
    // A URL entry seeds null edit fields; those are not edits and must not
    // erase the saved prompt or sampling settings.
    const localEdits = Object.fromEntries(
      Object.entries(local).filter(([, value]) => value != null),
    );
    const next = { ...sessionDraft(saved.draft), ...localEdits };
    current.last ??= JSON.stringify(sessionDraft({ ...draft, ...next }));
    current.loaded = true;
    setHydrated(current);
    useIterateStore.getState().patchDraft(runId, next);
  }, [
    enabled,
    key,
    tenant,
    hydrated,
    read.isFetching,
    read.isError,
    read.data,
    experimentId,
    runId,
    draft,
  ]);

  const serialized = JSON.stringify(sessionDraft(draft));
  useEffect(() => {
    const current = session.current;
    if (
      !enabled ||
      !canEdit ||
      hydrated !== current ||
      current?.key !== key ||
      !current ||
      current.last === serialized
    )
      return undefined;
    const isCurrent = () =>
      session.current === current &&
      tenantKey() === tenant &&
      useIterateStore.getState().draftOwners[runId] === current &&
      useIterateStore.getState().opened;
    const timer = setTimeout(() => {
      // Track the queued value, not only the acknowledged one: reverting an
      // edit while its POST is pending must enqueue the reverted draft too.
      current.last = serialized;
      // A slower earlier POST must finish before a newer draft is sent.
      current.writes = current.writes.then(async () => {
        if (!isCurrent()) return;
        try {
          await mutateAsync({
            experimentId,
            runId,
            draft: JSON.parse(serialized),
          });
        } catch {
          if (isCurrent())
            enqueueSnackbar(
              "Couldn't save the draft. Your edits are still available in this tab.",
              {
                variant: "warning",
              },
            );
        }
      });
    }, 300);
    return () => clearTimeout(timer);
  }, [
    enabled,
    canEdit,
    hydrated,
    key,
    tenant,
    serialized,
    experimentId,
    runId,
    mutateAsync,
  ]);

  return (
    !enabled ||
    (hydrated === session.current && hydrated?.key === key) ||
    read.isError
  );
}
