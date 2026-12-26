import { useEffect, useLayoutEffect, useMemo, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";

import {
  designAnswersKey,
  isDesignEnvId,
} from "src/api/simulate-environments/designDrafts";
import { harnessScenariosListKey } from "src/api/simulate-environments/scenariosHooks";
import { environmentVersionsKey } from "src/api/simulate-environments/versions";
import { useEnvironmentsStore } from "../store/useEnvironmentsStore";
import { useDesignBuild } from "./designBuild";
import { designAnswersOf, designEnvironmentOf } from "./designEnvironment";
import { useDesignDraftStore } from "./useDesignDraftStore";

interface DesignDraft {
  build?: { startedAt?: number } | null;
  connectedAgent?: { id?: string } | null;
}

interface DesignDrafts {
  drafts: Record<string, DesignDraft | undefined>;
}

interface EnvStates {
  patchEnvState: (envId: string, patch: object) => void;
}

/**
 * The environment a design draft's approved build makes, read from this browser
 * and never fetched; null for any other id. Its scenarios are written into the
 * per-env state as the build writes them.
 */
export default function useDesignEnvironment(envId: string) {
  const isDesign = isDesignEnvId(envId);
  const draft = useDesignDraftStore((s: DesignDrafts) =>
    isDesign ? s.drafts[envId] : null,
  );
  const build = useDesignBuild(isDesign ? envId : null);
  const { view, answers } = useMemo(
    () =>
      isDesign
        ? {
            view: designEnvironmentOf(draft, { build }),
            answers: designAnswersOf(envId),
          }
        : { view: null, answers: null },
    [isDesign, envId, draft, build],
  );
  const patchEnvState = useEnvironmentsStore((s: EnvStates) => s.patchEnvState);
  const queryClient = useQueryClient();
  // In a layout effect, so the answers are in place before any panel's first read.
  useLayoutEffect(() => {
    if (!isDesign) return;
    const queryKey = designAnswersKey(envId);
    queryClient.setQueryDefaults(queryKey, { gcTime: Infinity });
    queryClient.setQueryData(queryKey, answers);
  }, [isDesign, envId, answers, queryClient]);
  const envState = view?.envState;
  const latestEnvState = useRef(envState);
  latestEnvState.current = envState;
  const hasBuild = Boolean(draft?.build);
  const written = `${draft?.build?.startedAt}:${envState?.scenarios?.length ?? "none"}:${build?.status}:${draft?.connectedAgent?.id}`;
  useEffect(() => {
    if (!isDesign || !hasBuild) return;
    patchEnvState(envId, latestEnvState.current || { scenarios: [] });
    // The panels' reads answer from the draft, so they're asked again as the
    // build moves on.
    queryClient.invalidateQueries({ queryKey: environmentVersionsKey(envId) });
    queryClient.invalidateQueries({ queryKey: harnessScenariosListKey(envId) });
  }, [isDesign, envId, hasBuild, written, patchEnvState, queryClient]);
  return view?.env || null;
}
