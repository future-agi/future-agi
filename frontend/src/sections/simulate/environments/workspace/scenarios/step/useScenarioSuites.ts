import { useMemo } from "react";
import {
  useCreateNamedSuite,
  useNamedSuites,
  useUpdateNamedSuite,
} from "src/api/simulate-environments/namedSuites";

// The environment's named suites, with the create and update that the suites bar, the suites manager and Promote share.
export default function useScenarioSuites(
  envId: string,
  versioningEnabled: boolean,
) {
  const namedSuitesQuery = useNamedSuites(envId, {
    enabled: Boolean(envId && versioningEnabled),
  });
  const namedSuites = useMemo(
    () => namedSuitesQuery.data ?? [],
    [namedSuitesQuery.data],
  );
  const createNamedSuite = useCreateNamedSuite(envId);
  const updateNamedSuite = useUpdateNamedSuite(envId);
  return {
    namedSuites,
    loading: namedSuitesQuery.isLoading,
    createNamedSuite,
    updateNamedSuite,
  };
}

export type ScenarioSuites = ReturnType<typeof useScenarioSuites>;
