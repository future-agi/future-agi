import { useEffect, useMemo, useState } from "react";
import { useLocation, useSearchParams } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import {
  evidenceImportsKey,
  useEvidenceImports,
} from "src/api/simulate-environments/evidenceImports";
import { IMPORT_PARAM } from "../../../evidence/evidence.constants";
import {
  ADD_PARAM,
  HANDOFF_PARAMS,
  readHandoff,
  type Handoff,
} from "../../../evidence/sourcePanel";
import type { DraftImportNoticeItem } from "../NeedsReviewMenu";
import type { ScenarioAccess } from "./scenarioAccess";

// Adding scenarios and reviewing evidence imports, as the URL drives them: `?add=` opens the Add scenarios drawer and
// `?import=` one import's review. An evidence import opened from Observe or a dataset, or a transcript added here,
// lands as `?import=`.
export default function useScenarioImports(
  envId: string,
  { evidenceEnvId, addLockReason }: ScenarioAccess,
) {
  const location = useLocation();
  const [searchParams, setSearchParams] = useSearchParams();
  const queryClient = useQueryClient();
  const [blockedHandoff, setBlockedHandoff] = useState<{
    envId: string;
    handoff: Handoff;
  } | null>(null);
  const importId = evidenceEnvId ? searchParams.get(IMPORT_PARAM) : null;
  const closeImport = () => {
    const next = new URLSearchParams(searchParams);
    next.delete(IMPORT_PARAM);
    setSearchParams(next, { replace: true });
  };
  const openImport = (id: string) => {
    const next = new URLSearchParams(searchParams);
    next.set(IMPORT_PARAM, id);
    setSearchParams(next);
  };
  const evidenceImportsQuery = useEvidenceImports(evidenceEnvId);
  const draftImports: DraftImportNoticeItem[] = useMemo(
    () =>
      Array.isArray(evidenceImportsQuery.data) ? evidenceImportsQuery.data : [],
    [evidenceImportsQuery.data],
  );
  const [adding, setAdding] = useState(false);
  // The Observe and Datasets shortcuts land with `?add=`: the drawer opens on
  // it for anyone who may add scenarios here, as the button would.
  const addOpen = (adding || searchParams.has(ADD_PARAM)) && !addLockReason;
  // Resume on an import still drafting opens its progress in the drawer.
  const [resumeId, setResumeId] = useState<string | null>(null);
  const resumeImport = (id: string, state?: { drafting: boolean }) => {
    if (!state?.drafting) return openImport(id);
    setResumeId(id);
    setAdding(true);
  };
  // Closing the drawer ends the hand-off; one URL write, so a review opened
  // in the same moment keeps its `?import=`.
  const closeAdding = (reviewId?: string) => {
    setAdding(false);
    setResumeId(null);
    if (evidenceEnvId) {
      queryClient.invalidateQueries({
        queryKey: evidenceImportsKey(evidenceEnvId),
      });
    }
    const next = new URLSearchParams(searchParams);
    HANDOFF_PARAMS.forEach((key) => next.delete(key));
    if (reviewId) next.set(IMPORT_PARAM, reviewId);
    if (next.toString() !== searchParams.toString())
      setSearchParams(next, { replace: !reviewId });
  };
  // A hand-off this environment can't accept yet: capture it into a visible
  // warning before clearing the URL params so selected traces are never
  // silently dropped.
  const staleHandoff = Boolean(addLockReason) && searchParams.has(ADD_PARAM);
  useEffect(() => {
    if (!staleHandoff || !envId) return;
    const handoff = readHandoff(searchParams, location.state);
    if (handoff) setBlockedHandoff({ envId, handoff });
    closeAdding();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [staleHandoff, envId]);
  const activeBlockedHandoff =
    blockedHandoff && envId && blockedHandoff.envId === envId
      ? blockedHandoff.handoff
      : null;

  return {
    importId,
    closeImport,
    draftImports,
    addOpen,
    openAdding: () => setAdding(true),
    closeAdding,
    resumeId,
    resumeImport,
    activeBlockedHandoff,
    dismissBlockedHandoff: () => setBlockedHandoff(null),
  };
}

export type ScenarioImports = ReturnType<typeof useScenarioImports>;
