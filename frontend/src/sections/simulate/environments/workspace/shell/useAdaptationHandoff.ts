import { useEffect } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";

import { paths } from "src/routes/paths";
import { automaticRunOutcome } from "src/api/simulate-environments/runs";
import { myEnvironmentsListKey } from "src/api/simulate-environments/environments";
import type { WorkspaceJob } from "./workspaceShell.types";

/**
 * An adaptation is followed here as a job; once it finishes, the environment is the
 * composition it made, so the page moves there (the job itself has no details to load).
 */
export default function useAdaptationHandoff(
  envId: string,
  job: WorkspaceJob | undefined,
) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [searchParams] = useSearchParams();
  const automaticRun = job?.job?.metadata?.adaptation?.mode === "run";
  const inspectingAdaptation =
    automaticRun && searchParams.get("view") === "adaptation";
  const compositionId = job?.job?.metadata?.adaptation_result?.composition_id;
  const automaticRunStarted = automaticRunOutcome(job) === "started";
  useEffect(() => {
    if (inspectingAdaptation) return;
    if (
      compositionId &&
      compositionId !== envId &&
      (!automaticRun || automaticRunStarted)
    ) {
      queryClient.invalidateQueries({ queryKey: myEnvironmentsListKey() });
      navigate(
        automaticRun
          ? paths.dashboard.simulate.environments.workspaceTab(
              compositionId,
              "runs",
            )
          : paths.dashboard.simulate.environments.detail(compositionId),
        { replace: true },
      );
    } else if (automaticRun && searchParams.get("tab") !== "runs") {
      navigate(
        paths.dashboard.simulate.environments.workspaceTab(envId, "runs"),
        { replace: true },
      );
    }
  }, [
    automaticRun,
    automaticRunStarted,
    queryClient,
    compositionId,
    envId,
    navigate,
    inspectingAdaptation,
    searchParams,
  ]);

  return { automaticRun, inspectingAdaptation, compositionId };
}
