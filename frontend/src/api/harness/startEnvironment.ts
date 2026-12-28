import {
  type QueryClient,
  useMutation,
  useQueryClient,
} from "@tanstack/react-query";
import { buildImageWorld } from "src/api/simulate-environments/containerImageWorlds";
import { myEnvironmentsListKey } from "src/api/simulate-environments/environments";
import { harnessJobKeys } from "src/api/simulate-environments/harnessJobKeys";
import {
  createHarnessAdaptation,
  createHarnessCustomization,
} from "./releases";

interface StartedEnvironment {
  job: { job_id: string };
}

interface AdaptationRequest {
  suite_id: string;
  agent_version_id: string;
  name: string;
  idempotency_key: string;
  pairing: Record<string, string | null>;
  mode: "review" | "run";
}

interface CustomizationRequest {
  suite_id: string;
  name: string;
  change: string;
  idempotency_key: string;
  source_selection?: unknown;
}

interface ImageWorldBuildRequest {
  id: string;
  name?: string;
}

interface StartOptions {
  onStarted?: (environmentId: string) => void;
}

const environmentStarted =
  (queryClient: QueryClient, { onStarted }: StartOptions) =>
  ({ job }: StartedEnvironment) => {
    queryClient.invalidateQueries({ queryKey: harnessJobKeys.list() });
    queryClient.invalidateQueries({ queryKey: myEnvironmentsListKey() });
    onStarted?.(job.job_id);
  };

/** Starts a ready environment with the person's agent. */
export function useStartAdaptation(options: StartOptions = {}) {
  const queryClient = useQueryClient();
  return useMutation<StartedEnvironment, unknown, AdaptationRequest>({
    mutationFn: (request) => createHarnessAdaptation(request),
    onSuccess: environmentStarted(queryClient, options),
    networkMode: "always",
    meta: { errorHandled: true },
  });
}

/** Starts a private copy of a ready environment with the person's change. */
export function useStartCustomization(options: StartOptions = {}) {
  const queryClient = useQueryClient();
  return useMutation<StartedEnvironment, unknown, CustomizationRequest>({
    mutationFn: (request) => createHarnessCustomization(request),
    onSuccess: environmentStarted(queryClient, options),
    networkMode: "always",
    meta: { errorHandled: true },
  });
}

/** Builds a hosted environment from an inspected container image. */
export function useBuildImageWorld(options: StartOptions = {}) {
  const queryClient = useQueryClient();
  return useMutation<StartedEnvironment, unknown, ImageWorldBuildRequest>({
    mutationFn: ({ id, name }) => buildImageWorld(id, { name }),
    onSuccess: environmentStarted(queryClient, options),
    networkMode: "always",
    meta: { errorHandled: true },
  });
}
