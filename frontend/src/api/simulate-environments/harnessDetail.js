import { visibleScenarioTest } from "./reviewedScenarioText";
import { normalizeContainerImage } from "./containerImageWorlds";
import {
  benchmarkReleaseFromApi,
  upstreamUpdateFromApi,
} from "src/api/harness/publicBenchmarks.adapters";
import { environmentName } from "src/pages/dashboard/harness/harnessShared";
import {
  SOURCE_LED_STAGES,
  buildStatusFor,
  envStatusFor,
} from "src/sections/simulate/environments/helpers/harnessJobToRow";
import {
  AWAITING_USER_INPUT_STAGE,
  BUILD_STATUS,
  ENV_STATUS,
} from "src/sections/simulate/environments/myEnvironments.constants";

/**
 * §6 environment-detail adapter.
 *
 * Maps the `GET /harness-environments/{id}/` body onto the same `env` / `world`
 * / `envState` shapes the workspace already reads, so the existing panels light
 * up with real data. It is real-first: every section is null until the stage
 * that produces it finishes (§6/§7), so callers overlay fixtures/MOCK_WORLD for
 * whatever is still null. New structured fields the contract added — amendments
 * ({subject,note}[]), the sub-goal catalogue, end_conditions, world.stores,
 * personas — are attached to `env` verbatim so panels can prefer them over the
 * fixture derivations.
 *
 * Pure and side-effect free: unit-tested against the contract's example JSON.
 */

const AGENT_TYPE = { voice: "voice", chat: "text" };

// contract.tools[] → the { name, args, desc } shape stageOutputsToWorld emits.
const toWorldTool = (tool, certifications = {}) =>
  typeof tool === "string"
    ? {
        name: tool,
        args: [],
        desc: tool,
        certification: certifications[tool] || null,
      }
    : {
        name: tool?.name,
        args: tool?.args || [],
        desc: tool?.description || tool?.name || "",
        argTypes: tool?.arg_types || undefined,
        requires: tool?.requires || undefined,
        argUnits: tool?.arg_units || undefined,
        returns: tool?.returns || undefined,
        refuses: tool?.refuses || undefined,
        effects: tool?.effects || undefined,
        origin: tool?.origin || undefined,
        effect: tool?.effect || undefined,
        effectKind: tool?.effect_kind || null,
        effectEvidence: tool?.effect_evidence || null,
        certification: certifications[tool?.name] || null,
      };

const certificationsByTool = (certifications) =>
  Object.fromEntries(
    (Array.isArray(certifications) ? certifications : [])
      .filter((entry) => entry?.tool)
      .map((entry) => [entry.tool, entry]),
  );

const nonEmpty = (value) => (value && Object.keys(value).length ? value : null);

const runtimeExtras = (runtime) => {
  const { services, ...rest } = runtime || {};
  return Object.keys(rest).length ? rest : null;
};

// world.stores[] → the seed.tables[] shape the SeededDataCard / schema surfaces
// read: one row per table with { name, rows, note }. The note carries the
// store's capability + engine so the provenance is legible.
const storeTables = (stores = []) =>
  (Array.isArray(stores) ? stores : []).flatMap((store) =>
    (Array.isArray(store?.tables) ? store.tables : [])
      .filter((table) => !table?.internal)
      .map((table) => ({
        name: table?.name,
        rows: table?.rows,
        note: [store?.capability, store?.engine].filter(Boolean).join(" · "),
      })),
  );

const internalTableNames = (contract, world) =>
  new Set(
    [
      ...(world?.stores || []).flatMap((store) => store?.tables || []),
      ...(contract?.data_schema_tables || []),
    ]
      .filter((table) => table?.internal)
      .map((table) => table.name),
  );

const withoutTables = (tables, names) =>
  tables && typeof tables === "object" && !Array.isArray(tables)
    ? Object.fromEntries(
        Object.entries(tables).filter(([name]) => !names.has(name)),
      )
    : null;

// §6 scenario → the flat scenario-pool row the ScenarioTable/Detail read. Real
// per-scenario sub_goals become `subTasks` (the row's real-first source that
// ScenarioDetail already prefers over the fixture), and use_case is copied
// verbatim so Flows grouping matches `real_use_cases` by exact string.
const normalizeScenarioPersona = (persona) => {
  if (!persona) return null;
  if (typeof persona === "string") {
    const trimmed = persona.trim();
    return trimmed ? { name: trimmed } : null;
  }
  return typeof persona === "object" ? persona : null;
};

export const toScenarioRow = (row) => ({
  id: row?.scenario_key || row?.scenario_id || row?.name,
  name: row?.name,
  title: row?.name,
  task: row?.instruction,
  situation: row?.situation || row?.instruction,
  useCase: row?.use_case || "Generated test case",
  expected: visibleScenarioTest(row?.outcome || row?.tests || ""),
  persona: normalizeScenarioPersona(row?.persona),
  surfaceTask: row?.surface_task || null,
  status: row?.status,
  callExecutionId: row?.call_execution_id || null,
  subTasks: (Array.isArray(row?.sub_goals) ? row.sub_goals : []).map((sg) => ({
    id: sg?.name,
    label: sg?.what || sg?.name,
    kind: sg?.kind,
    ...(sg?.output && { output: sg.output }),
    ...(sg?.overlay && { overlay: sg.overlay }),
  })),
  callActors: Array.isArray(row?.actors) ? row.actors : [],
  // {code, message} when the scenario cannot work as set, else null.
  doorProblem: row?.door_problem,
  evidenceOrigin: row?.evidence_origin ?? null,
  mediaPreviewUrl: row?.media_preview_url ?? row?.mediaPreviewUrl ?? null,
  mediaKind: row?.media_kind ?? row?.mediaKind ?? "",
  materializationSpec:
    row?.materialization_spec ?? row?.materializationSpec ?? null,
  groundTruthDigest: row?.ground_truth_digest ?? row?.groundTruthDigest ?? "",
  split: row?.split ?? "",
});

// evaluations.selected[] → the applied-eval rows useAppliedEvals/EvalRow read.
const toEvalRow = (evalRow) => ({
  id: evalRow?.id,
  name: evalRow?.name,
  blurb: evalRow?.description || "",
  runnable: evalRow?.runnable ?? true,
});

export function harnessDetailToEnvironment(detail) {
  if (!detail) return null;
  const overview = detail.overview || {};
  const contract = detail.contract || null;
  const world = detail.world || null;
  const settings = detail.settings || {};

  const certifications = certificationsByTool(contract?.tool_certification);
  const tools = contract?.tools
    ? contract.tools
        .map((tool) => toWorldTool(tool, certifications))
        .filter((t) => t.name)
    : null;
  const rules = contract?.hard_constraints
    ? contract.hard_constraints.map(String).filter(Boolean)
    : null;
  const description = contract?.one_liner || overview.description || null;
  const services = world?.runtime?.services || null;
  const seedTables = world?.stores ? storeTables(world.stores) : null;
  const internalTables = internalTableNames(contract, world);
  const domainTag =
    contract?.domain && typeof contract.domain === "object"
      ? contract.domain
      : null;
  const domain =
    overview.domain ||
    domainTag?.label ||
    (typeof contract?.domain === "string" ? contract.domain : null) ||
    null;

  // Only set world keys we actually have, so the caller can overlay fixtures for
  // the rest (same contract as stageOutputsToWorld's partial world).
  const derivedWorld = {};
  if (tools?.length) derivedWorld.tools = tools;
  if (rules?.length) derivedWorld.rules = rules;
  if (description) derivedWorld.description = description;
  if (seedTables?.length || services?.length) {
    derivedWorld.seed = { tables: seedTables || [], services: services || [] };
  }

  const resolvedStatus = overview.status
    ? envStatusFor(overview.stage, overview.status)
    : undefined;
  const env = {
    id: detail.id || overview.id,
    name: overview.name || environmentName({ job_id: detail.id }),
    description,
    domain,
    domainTag,
    // The header's one-line subtitle. The description already opens the
    // Overview, so the subtitle names the domain instead; none when unset.
    tagline: domain,
    agentType: AGENT_TYPE[overview.agent_type] || overview.agent_type || null,
    // The channel is the backend's own voice-or-chat answer. The contract's
    // raw modality uses the authoring vocabulary ("text" for chat), which the
    // UI's channel list doesn't know.
    surface: overview.agent_type || undefined,
    status: resolvedStatus,
    buildStatus:
      overview.stage === AWAITING_USER_INPUT_STAGE
        ? BUILD_STATUS.NEEDS_INPUT
        : SOURCE_LED_STAGES.has(overview.stage)
          ? BUILD_STATUS.BUILDING
          : overview.status
            ? buildStatusFor(overview.status)
            : BUILD_STATUS.BUILDING,
    awaitingApproval: resolvedStatus === ENV_STATUS.AWAITING_APPROVAL,
    contractReady: Boolean(contract),
    tools: derivedWorld.tools,
    rules: derivedWorld.rules,
    seed: derivedWorld.seed,
    evalPreset: contract?.chosen_evals || undefined,
    testSubject: overview.agent ?? null,
    agentVersion: overview.agent_version ?? null,
    agentPolicy: overview.agent_policy ?? null,
    platform: {
      runTestId: overview.run?.run_test_id,
      testExecutionId: overview.run?.test_execution_id,
      simulationUrl: overview.run?.simulation_url,
    },
    // New structured contract fields, attached verbatim so panels can prefer
    // them over the fixture derivations (fixture fallback stays for nulls).
    amendments: contract?.amendments || null,
    subGoals: contract?.sub_goals || null,
    callActors: contract?.call_actors || null,
    endConditions: contract?.end_conditions || null,
    useCases: contract?.real_use_cases || null,
    useCaseDetails: contract?.real_use_case_details || null,
    ruleDetails: contract?.hard_constraint_details || null,
    personas: world?.personas || null,
    stores: world?.stores || null,
    callDirection:
      contract?.call_direction ?? settings.agent?.call_direction ?? null,
    // Where the agent was read from (`settings.source`: kind, repository, ref)
    // and how it is run (`settings.agent.mode`), for the Overview's facts.
    source: settings.source ?? null,
    agentMode: settings.agent?.mode ?? null,
    connector: settings.agent?.connector ?? null,
    allowProductionScenarios: settings.allow_production_scenarios ?? true,
    workspaceId: settings.workspace_id ?? null,
    containerImage: normalizeContainerImage(overview.container_image),
    // Real per-table field types, when ALK read them from source. Empty for
    // provider agents, which have none.
    dataSchema: withoutTables(contract?.data_schema, internalTables),
    dataSchemaColumns: withoutTables(
      contract?.data_schema_columns,
      internalTables,
    ),
    dataStore: contract?.data_store || null,
    toolEntrypoints: contract?.tool_entrypoints || null,
    toolStatus: contract?.tool_status,
    // An open draft's contract, which runs do not use until it is saved.
    contractFromDraft: Boolean(contract?.from_draft),
    faultTargets: contract?.fault_targets,
    worldTables: world?.tables,
    worldSurface: world?.surface || null,
    worldTotalRows: world?.total_rows,
    // `edit`, `list` or null (tab hidden).
    actorsTab: detail.actors_tab,
    // The workers the app's source declares; a run shows which took part.
    workers: contract?.workers || null,
    systemPromptExcerpt: contract?.system_prompt_excerpt || null,
    systemPrompt: contract?.system_prompt || null,
    systemPromptOrigin: contract?.system_prompt_origin || null,
    baseEnvironment: nonEmpty(contract?.base_environment),
    refusalSignature: contract?.refusal_signature || null,
    actors: contract?.actors || null,
    runtime: runtimeExtras(world?.runtime),
    counts: {
      flows: overview.flows_count ?? null,
      guardrails: overview.guardrails_count ?? null,
      personas: overview.personas_count ?? null,
      subGoals: overview.sub_goals_count ?? null,
      scenarios: overview.scenario_count ?? null,
      tools: overview.tools_count ?? null,
      runs: overview.runs_count ?? null,
      evaluations: overview.evaluations_count ?? null,
    },
    // Provenance by actual presence: a field the §6 payload carried is "real";
    // one still null (built later, or an older job) stays "mock" so the caller's
    // fixture/MOCK_WORLD fallback is badged honestly.
    provenance: {
      tools: tools?.length ? "real" : "mock",
      rules: rules?.length ? "real" : "mock",
      description: description ? "real" : "mock",
      seedTables: seedTables?.length ? "real" : "mock",
      seedServices: services?.length ? "real" : "mock",
      scenarios: detail.scenarios?.length ? "real" : "mock",
    },
    benchmarkRelease: benchmarkReleaseFromApi(
      overview?.benchmark_release ?? detail.benchmark_release,
    ),
    upstreamUpdate: upstreamUpdateFromApi(
      overview?.upstream_update ?? detail.upstream_update,
    ),
    // A composition or locked public benchmark is assembled from a sealed release and has no contract of its own.
    detailReady:
      contract != null ||
      detail.composition != null ||
      (overview?.benchmark_release ?? detail.benchmark_release) != null,
  };

  const scenarios = Array.isArray(detail.scenarios)
    ? detail.scenarios.map(toScenarioRow)
    : null;
  const selectedEvals = Array.isArray(detail.evaluations?.selected)
    ? detail.evaluations.selected.map(toEvalRow)
    : null;

  const agentConnector =
    settings.agent?.connector || overview.agent_type || "auto";
  const envState = {
    agent: {
      typeId: agentConnector,
      via: "endpoint",
      values: {},
      connectedAt: overview.last_updated || overview.created_at,
    },
    scenarios: scenarios || undefined,
    scenarioSource: "harness",
    evals: selectedEvals || [],
    runs: [],
  };

  return { env, world: derivedWorld, envState, overview, contract, detail };
}
