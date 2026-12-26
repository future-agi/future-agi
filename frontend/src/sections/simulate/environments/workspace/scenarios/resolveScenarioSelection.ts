import { isDesignEnvId } from "src/api/simulate-environments/designDrafts";
import { resolveScenarioSelection as resolveFromApi } from "src/api/simulate-environments/scenarioSelection";
import { designScenarioRowsOf } from "../../design/designEnvironment";
import type { ServedScenarioRow } from "./step/scenariosStep.types";

interface SelectionOptions<Picked> {
  search?: string;
  filters?: Record<string, string | string[]>;
  mode: string;
  marked?: string[];
  pick: (row: ServedScenarioRow) => Picked;
}

/** The selected scenario rows, each through `pick`; a design draft's come from this browser. */
export default function resolveScenarioSelection<Picked>(
  envId: string,
  options: SelectionOptions<Picked>,
): Promise<Picked[]> {
  return resolveFromApi(envId, {
    ...options,
    search: options.search,
    ...(isDesignEnvId(envId)
      ? { designRows: designScenarioRowsOf(envId) }
      : {}),
  });
}
