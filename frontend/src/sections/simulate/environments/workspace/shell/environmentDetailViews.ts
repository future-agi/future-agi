import { toScenarioRow } from "src/api/simulate-environments/harnessDetail";
import type { HarnessEnvironmentDetailApi } from "src/generated/api-contracts/api.schemas";

type Detail = HarnessEnvironmentDetailApi | null | undefined;

// Overview summary tiles need the detail's real counts: the job poll (which
// drives env/envState) carries the scenarios list but not the eval or run
// counts.
export const overviewCountsOf = (detail: Detail) =>
  detail
    ? {
        scenarios: detail.overview?.scenario_count ?? detail.scenarios?.length,
        evaluations:
          detail.overview?.evaluations_count ??
          detail.evaluations?.selected?.length,
        runs: detail.overview?.runs_count,
        hardRules: detail.contract?.hard_constraints?.length,
      }
    : undefined;

// Real world content for the Overview (stores/amendments/dependencies),
// so those cards render live data and an honest empty state instead of the
// fixture. Undefined for a non-backed env.
export const overviewWorldOf = (detail: Detail) =>
  detail
    ? {
        stores: detail.world?.stores ?? [],
        amendments: detail.contract?.amendments ?? [],
        dependencies: detail.contract?.dependencies ?? [],
        runtimeDependencies: detail.contract?.runtime_dependencies ?? [],
      }
    : undefined;

// Real capability-graph branches for a backed env: tools names,
// real_use_cases (flows), world.personas names, hard_constraints (guardrails).
// A branch with nothing in it is left out of the graph, never filled with a
// fixture.
export const graphDataOf = (detail: Detail) =>
  detail
    ? {
        tools: (detail.contract?.tools ?? [])
          .map((t) => t?.name)
          .filter(Boolean),
        flows: detail.contract?.real_use_cases ?? [],
        personas: (detail.world?.personas ?? [])
          .map((p) => p?.name)
          .filter(Boolean),
        guardrails: detail.contract?.hard_constraints ?? [],
      }
    : undefined;

export const contractScenariosOf = (detail: Detail) =>
  detail && Array.isArray(detail.scenarios)
    ? detail.scenarios.map(toScenarioRow)
    : undefined;
