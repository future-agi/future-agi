/* eslint-env node */
/* eslint-disable no-console */
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { generate } from "orval";
import { attachmentTransport } from "./attachment-client.mjs";
import prettier from "prettier";
import { checkGeneratedOutput } from "./lib/check-generated-output.mjs";

import {
  deduplicateTypeAliases,
  makeObjectPropertiesNullable,
  preserveDefaultLiterals,
} from "./openapi-typescript.mjs";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const frontendRoot = path.resolve(__dirname, "..");
const repoRoot = path.resolve(frontendRoot, "..");
const swaggerPath = path.join(
  repoRoot,
  "api_contracts",
  "openapi",
  "swagger.json",
);
const outputDir = path.join(frontendRoot, "src", "generated", "api-contracts");
const mutatorPath = path.join(
  frontendRoot,
  "src",
  "api",
  "contracts",
  "openapi-mutator.js",
);

const HTTP_METHODS = new Set([
  "get",
  "put",
  "post",
  "delete",
  "options",
  "head",
  "patch",
  "trace",
]);

function collectDefinitionRefs(obj, refs = new Set()) {
  if (!obj || typeof obj !== "object") return refs;
  if (Array.isArray(obj)) {
    obj.forEach((item) => collectDefinitionRefs(item, refs));
    return refs;
  }
  if (typeof obj.$ref === "string" && obj.$ref.startsWith("#/definitions/")) {
    refs.add(obj.$ref);
  }
  Object.values(obj).forEach((value) => collectDefinitionRefs(value, refs));
  return refs;
}

export function resolveTransitiveDefinitions(allDefinitions, refs) {
  const allRefs = new Set(refs);
  const missingRefs = new Set();
  let changed = true;
  while (changed) {
    changed = false;
    for (const ref of [...allRefs]) {
      const name = ref.replace("#/definitions/", "");
      const definition = allDefinitions[name];
      if (!definition) {
        missingRefs.add(ref);
        continue;
      }
      const nestedRefs = collectDefinitionRefs(definition);
      for (const nestedRef of nestedRefs) {
        if (!allRefs.has(nestedRef)) {
          allRefs.add(nestedRef);
          changed = true;
        }
      }
    }
  }
  if (missingRefs.size > 0) {
    const missingList = [...missingRefs].sort().join(", ");
    throw new Error(
      `Dangling OpenAPI $ref definition(s) in swagger.json: ${missingList}`,
    );
  }
  return allRefs;
}

// Swagger 2 needs vendor extensions for nullability and discriminated unions.
// Orval understands the equivalent OpenAPI 3 keywords, but drops x-nullable.
// Normalize the host-status wire contract before generation rather than patching
// generated TS/Zod. Keep existing endpoint generation/legacy rewrites unchanged.
function normalizeHostStatusSchema(schema) {
  if (!schema || typeof schema !== "object") return schema;
  if (Array.isArray(schema)) return schema.map(normalizeHostStatusSchema);
  let result = Object.fromEntries(
    Object.entries(schema).map(([key, value]) => [
      key,
      normalizeHostStatusSchema(value),
    ]),
  );
  // The legacy alternative exposes additive properties for Swagger tooling,
  // but maxProperties == required.length forbids every optional property.
  // Orval drops maxProperties, so express that same closed branch structurally
  // before generation. Otherwise a partial restore group matches the legacy
  // branch and is silently accepted (or stripped) by the generated parser.
  if (
    result.type === "object" &&
    result.additionalProperties === false &&
    Array.isArray(result.required) &&
    result.maxProperties === result.required.length
  ) {
    result.properties = Object.fromEntries(
      Object.entries(result.properties || {}).filter(([key]) =>
        result.required.includes(key),
      ),
    );
  }
  const nullable = result["x-nullable"] === true;
  delete result["x-nullable"];
  if (result["x-oneOf"]) {
    result = { description: result.description, oneOf: result["x-oneOf"] };
  } else if (result["x-anyOf"]) {
    result = { description: result.description, anyOf: result["x-anyOf"] };
  }
  return nullable ? { anyOf: [result, { type: "null" }] } : result;
}

export function normalizeSwaggerSchema(schema) {
  if (!schema || typeof schema !== "object") return schema;
  if (Array.isArray(schema)) return schema.map(normalizeSwaggerSchema);
  let result = Object.fromEntries(
    Object.entries(schema).map(([key, value]) => [
      key,
      normalizeSwaggerSchema(value),
    ]),
  );
  // The legacy alternative exposes additive properties for Swagger tooling,
  // but maxProperties == required.length forbids every optional property.
  // Orval drops maxProperties, so express that same closed branch structurally
  // before generation. Otherwise a partial restore group matches the legacy
  // branch and is silently accepted (or stripped) by the generated parser.
  if (
    result.type === "object" &&
    result.additionalProperties === false &&
    Array.isArray(result.required) &&
    result.maxProperties === result.required.length
  ) {
    result.properties = Object.fromEntries(
      Object.entries(result.properties || {}).filter(([key]) =>
        result.required.includes(key),
      ),
    );
  }
  const nullable = result["x-nullable"] === true;
  delete result["x-nullable"];
  // The recursive JSON-value rewrite already includes null. Adding another
  // wrapper would change its alias shape before that rewrite can recognize it.
  if (result["x-json-value"]) return result;
  // swagger2openapi leaves parameter-level vendor extensions on the parameter,
  // although nullability belongs to its converted schema, not the OAS3 parameter.
  if (nullable && typeof result.in === "string" && result.schema) {
    return { ...result, schema: { ...result.schema, nullable: true } };
  }
  if (result["x-oneOf"]) {
    result = { description: result.description, oneOf: result["x-oneOf"] };
  } else if (result["x-anyOf"]) {
    result = { description: result.description, anyOf: result["x-anyOf"] };
  }
  if (!nullable) return result;
  // Orval otherwise emits invalid `interface Name { ... } | null` for named
  // objects. An explicit union produces a type alias and preserves object shape.
  if (
    result.properties ||
    result.$ref ||
    result.oneOf ||
    result.anyOf ||
    result.allOf
  ) {
    const annotations = {};
    for (const key of ["default", "description", "readOnly"]) {
      if (Object.hasOwn(result, key)) {
        annotations[key] = result[key];
        delete result[key];
      }
    }
    const nonNullBranch =
      Array.isArray(result.allOf) &&
      result.allOf.length === 1 &&
      Object.keys(result).length === 1
        ? result.allOf[0]
        : result;
    return { ...annotations, anyOf: [nonNullBranch, { type: "null" }] };
  }
  return { ...result, nullable: true };
}

// Run Epoch from an Error Feed issue sends these nested objects as null. drf-yasg
// writes x-nullable beside no $ref, so the nullable ones are named here.
const EPOCH_NULLABLE_REFS = [
  "issue",
  "report",
  "failure",
  "plan",
  "diagnosis",
  "baseline_run",
  "checked_version",
  "current_agent_version",
  "closed_by",
  "variations_progress",
  "queue",
];
const AGENT_FIX_ISSUE_NULLABLE_REFS = {
  SimulationEvidenceCall: ["goals"],
  // With no environment picked the plan has no ship readiness.
  AgentFixIssuePlan: [
    "environment",
    "blocked",
    "issue_scenarios",
    "ship",
    "linked_agent",
    "diagnosis",
  ],
  // A pull request that can open has no reason it can't.
  AgentFixShipReadiness: ["blocked"],
  // A launch nothing refuses has neither refusal; a run whose environment has no
  // agent version has no agent, and an agent Epoch can't change ships nothing.
  AgentFixLaunchOptions: [
    "blocked",
    "variations_blocked",
    "agent",
    "ship",
    "quotas",
    "must_pass_summary",
  ],
  // Unlimited monthly spend sends remaining_spend_credits as null.
  AgentFixOrgQuotas: [],
  AgentFixIssueJob: ["issue", "ending", "baseline", "epoch"],
  AgentFixIssueJobDetail: ["issue", "ending", "baseline", "epoch"],
  // The epoch an issue's page opens: before it ends it has no report, and only a
  // failed one has a failure.
  AgentFixRun: EPOCH_NULLABLE_REFS,
  AgentFixRunDetail: [...EPOCH_NULLABLE_REFS, "recheck_preview"],
  // Only an attempt from a person's own coding agent, verify-change, or re-check has these.
  AgentFixRequest: ["outside_candidate", "verify_change", "recheck"],
  // An Epoch that ended with no winner names none; only budget-capped runs carry stopped_at_budget.
  AgentFixReport: ["stopped_at_budget"],
  AgentFixRecheckSpec: [],
  AgentFixRecheckPreview: [],
  AgentFixNotify: [],
  // An undecided design has no agent_type yet.
  AgentFixListEnvironment: [],
  AgentFixDisposition: [],
  AgentFixCandidate: ["verdict"],
  AgentFixCandidateDetail: ["verdict"],
  AgentFixVerdict: [],
  AgentFixCheckRun: [],
  AgentFixVariationsProgress: [],
  AgentFixBaselineRun: [],
  AgentFixCheckedVersion: [],
  AgentFixVerifyChangeSpec: [],
  AgentFixVerifyAgentVersion: [],
  AgentFixVerifyBaselineRun: [],
  AgentFixVerifyOptions: ["counts", "blocked"],
  AgentFixOverride: ["by"],
  // A candidate whose patch could not be read has no change line.
  AgentFixCandidateWording: ["changes"],
  // A coding agent's brief nothing refuses has no refusal; a run with no agent version
  // has no agent. An attempt's verdict has no ending or failure before it ends.
  AgentFixCodingAgentBrief: ["agent", "blocked"],
  AgentFixAttemptVerdict: ["failure"],
  AgentFixContinue: [],
  AgentFixEngineReport: ["plan", "diagnosis", "failure", "stopped_at_budget"],
  AgentFixQueue: [],
};
// A locked version's locker and unlocker, and a lock preview's refusal, are sent as null,
// as is the ready release of a lock that takes no ready release's split.
// A lock refusal has no nested ref; it is listed so its scalar fields keep their null.
const HARNESS_LOCKED_VERSION_NULLABLE_REFS = {
  HarnessLockedVersion: ["locked_by", "unlocked_by", "ready_release"],
  HarnessLockPreview: ["refusal", "ready_release"],
  HarnessLockRefusal: [],
};
// An environment with no Fix run reads null; a readiness row or worker with nothing to
// repair has no fix, and a fix with nothing to recheck or no category sends null.
const HARNESS_READINESS_NULLABLE_REFS = {
  HarnessReadinessFixResponse: ["fix"],
  HarnessCapabilityRow: ["fix"],
  HarnessCapabilitySelectionRow: ["fix"],
  WorkerBoundary: ["fix"],
  HarnessCapabilityFix: ["recheck"],
};
// An evidence import's review, its cases and their detail send these as null: no
// project or dataset for a transcript import, no Epoch yet or nothing that blocks one,
// not stopped, a case that is no variant or merged into nothing, a source that cannot be
// read now, and a case with no draft or notes yet. EvidenceImportCase itself is
// patched in the post-processing below, with the import it is part of.
const EVIDENCE_IMPORT_NULLABLE_REFS = {
  EvidenceImportReview: [
    "source_name",
    "project_id",
    "dataset_id",
    "epoch_blocker",
    "epoch",
  ],
  EvidenceProgress: ["stopped_reason"],
  EvidenceEpoch: [
    "baseline_run_id",
    "baseline_run_test_id",
    "fix_run_id",
    "ending",
  ],
  EvidenceReviewCase: ["variant_of", "merged_into"],
  EvidenceImportCaseDetail: [
    "changed_since_import",
    "duplicate_of",
    "started_at",
    "ended_at",
    "draft",
    "notes",
  ],
  EvidenceDraft: ["fixture", "door_problem"],
  EvidenceImportListItem: ["source_name"],
  EvidenceDatasetColumns: ["expected"],
  EvidenceImportRunEpoch: ["cost_limit_usd"],
};
// An ask's evaluation listing and check: an evaluation not applied to the run has no
// config id, an input nothing suggests a kind for has none, and a listing with
// nothing to say has no refusal. The check's own refusal is null when it would launch.
const ASK_LISTING_NULLABLE_REFS = {
  AskEvaluationInput: [],
  AskEvaluation: [],
  AskEvaluationsResponse: ["unavailable"],
  AskCheckResponse: ["refusal"],
};
const RUN_BUDGET_NULLABLE_REFS = {
  HarnessRunCostEstimate: [],
  RunCostSummary: [],
  RunCostDetail: [],
  RunCostByAction: [],
  SimulationRunPolicy: [],
  SimulationRunPolicyWrite: [],
  RunLimitRefusal: [],
};
const RL_UI_NULLABLE_REFS = {
  RlUiAttemptDetail: ["weighted_reward"],
  RlUiAttemptRow: ["weighted_reward"],
  RlUiCompareRun: ["held_out"],
  RlUiHeldOutStartRequest: ["harness"],
  RlUiRunDetail: ["lock"],
  RlUiRunRow: ["lock", "held_out"],
  RlUiScenarioRow: ["most_common_failure"],
  RlUiSupport: ["lock"],
  RlUiWeightedReward: ["progress", "score"],
  RlUiWorkspaceRunRow: ["active_lock", "run"],
};
// Annotation scores: a number with no answers behind it, a score that says no
// range, a period before without scores, and an item without a title are null.
const SCORE_PAGE_NULLABLE_REFS = {
  ScoreAnalyticsDistribution: [],
  ScoreAnalyticsTrendPoint: [],
  ScoreAnalyticsPoint: [],
  ScoreAnalyticsPair: [],
  ScoreAnalyticsAgreement: [],
  ScoreAnalyticsResponse: ["distribution", "agreement", "details"],
  ScoreItemRef: [],
  ScoreHeadline: [],
  ScoreBefore: [],
  ScoreChange: [],
  ScoreScale: [],
  ScoreGiver: [],
  ScoreGivenBy: [],
  ScoreReviewerAnswer: [],
  ScoreDifference: [],
  ScoreReviewers: [],
  ScoreEndUsers: [],
  ScoreCompareWith: [],
  ScoreWritten: [],
  ScoreDetails: ["before", "change", "reviewers", "end_users"],
  ScoreSpreadBar: [],
  ScoreOverviewRow: ["before", "change"],
  ScoreOverviewResponse: [],
};
// Existing definitions where only the listed fields should become nullable,
// keeping the rest of each definition's schema unchanged.
const NULLABLE_FIELDS_ONLY = {
  // No latency when none of the requests reached the provider.
  GatewayProviderStatus: ["avg_latency"],
  RunExecution: ["cost"],
  HarnessJobRead: ["cost"],
  HarnessRunCreate: ["max_credits"],
  HarnessRunCreateResponse: ["max_credits"],
  HarnessRunSubmitResponse: ["max_credits"],
  ExecuteRunTest: ["max_credits"],
  RunTestExecutionResponse: ["max_credits"],
  CallExecutionRerun: ["max_credits"],
  // A binding may have no name, and reports no average when nothing is graded.
  EvalBindingSummary: ["name", "avg_score"],
  // A template reports no total when none of its bindings has anything graded.
  EvalTemplateSummary: ["total_pass_rate", "total_avg", "total_choices_avg"],
  // A version nobody put back into use, or a person the reader may not see named.
  OrgConfigVersion: [
    "created_by_name",
    "last_activation",
    "last_guardrail_change",
  ],
  OrgConfigActivation: ["by", "from_version"],
  OrgConfigGuardrailChange: ["by"],
  // A run with no optimiser analysis yet returns { response: null, status: "completed" }.
  OptimiserAnalysisResultPayload: ["response"],
  // A task with no run condition or webhook rule returns null for it.
  EvalTaskDetailsResult: ["run_condition", "webhook_condition"],
};
const NULLABLE_REFS = {
  // Status always includes the device timestamp and recovery count, even when null.
  TOTPStatus: [],
  TwoFactorStatus: [],
  // A checking or paused adaptation has no final proof, failure, or composition yet.
  HarnessAdaptationDesign: [],
  ...AGENT_FIX_ISSUE_NULLABLE_REFS,
  ...EVIDENCE_IMPORT_NULLABLE_REFS,
  ...HARNESS_LOCKED_VERSION_NULLABLE_REFS,
  ...HARNESS_READINESS_NULLABLE_REFS,
  ...ASK_LISTING_NULLABLE_REFS,
  ...RUN_BUDGET_NULLABLE_REFS,
  ...RL_UI_NULLABLE_REFS,
  ...SCORE_PAGE_NULLABLE_REFS,
  // No nested refs; listed so a member's issue ids and a last page's next keep null.
  HarnessSuiteMember: [],
  HarnessSuiteMemberPage: [],
  // First and last pages use null links rather than omitting them.
  AgentDefinitionListPaginatedResponse: [],
  // An agent without linked observability has no Observe project.
  AgentDefinitionListResponse: ["observe_project"],
  // Tracing setup hints omit entry when absent.
  AgentTracingSetup: [],
  // Global sample folders have no organization, workspace, parent or creator.
  // No nested refs; listed so those fields' x-nullable keeps null.
  PromptFolder: [],
  // Client libraries: notice is null when no deprecated client is active;
  // replacement is null for current, maintained and unidentified rows.
  ClientLibraryItem: ["replacement"],
  ClientNotice: ["replacement"],
  ClientRegistryEntry: [],
  ClientLibrariesResponse: ["notice"],
  // Workspace settings as code: nullable fields on plan changes, apply results,
  // pending/unpromoted plans, and managed setting items.
  PlanChange: ["object_id", "before_spec", "before_version_id", "removed_at"],
  ChangeResult: [
    "error_code",
    "message",
    "object_id",
    "after_hash",
    "new_version_id",
    "removed_at",
  ],
  ConfigPlanResponse: [
    "source_workspace",
    "source_plan_ref",
    "created_by",
    "applied_by",
    "applied_at",
  ],
  CreatePlanRequest: ["source_workspace_id"],
  ManagedSettingItem: ["last_plan"],
  // SDK URLs are null on Future AGI Cloud, where the SDK defaults apply.
  DeploymentInfoResult: ["sdk_urls"],
  // A passed check has no error type, and an unread mirror has no lag or counts.
  // No nested refs; listed so those fields' x-nullable keeps null.
  PgMirrorHealth: [],
  CdcHealth: [],
  TrajectDbHealthResponse: [],
  TrajectDbHealthErrorResponse: [],
  // A comparison with no day both groups ran has no grid or sides, and a grid
  // cell with too few traces is null.
  WhyCompareResult: ["interaction_grid", "sides"],
  WhyGridColumn: ["with", "without"],
  // RL access attempts: a "train my model" episode has no trainer session, and an
  // attempt still running has no reward, end or grading yet.
  RlAccessSession: [],
  RlAccessResponse: ["lock", "trainer_key"],
  RlAccessLock: [],
  RlAccessTrainerKey: [],
  RlUiWorkspaceRunRow: ["active_lock", "run"],
  RlUiRunRow: ["lock", "held_out"],
  RlUiRunDetail: ["lock"],
  RlUiSupport: ["lock"],
  RlUiCompareTraining: [],
  RlUiCompareHeadline: [],
  // A topic's conversation: one in no topic, with no reading, or whose text is
  // stored has null there; a message that is no tool call has no tool, one shown
  // whole no cut, and a reading may name no turn. What was not measured is null.
  TopicTranscript: ["topic", "reading", "diagnosis"],
  TopicTranscriptTurn: ["tool"],
  TopicTranscriptLinks: [],
  TopicTranscriptExchange: [],
  // Nobody checked it; somebody whose account is gone; no turn named.
  TopicDiagnosis: ["verdict"],
  TopicVerdict: ["by"],
  // Null takes back what one said before.
  TopicVerdictRequest: [],
  TopicDiagnosisQuote: [],
  TopicDiagnosisMetrics: [],
  TopicDiagnosisEval: [],
  // A card of a unit marked deleted has no diagnosis; only the list of those
  // that ended badly counts days, only the ids say how many are checked, and a
  // last page has no next one.
  TopicExampleCard: ["diagnosis"],
  TopicSessions: ["daily", "checked"],
  // Dataset table columns and upload progress carry null for unset column
  // flags/scores and unreached lifecycle timestamps or error messages.
  DatasetTableColumn: [],
  DatasetCreationProgressResult: [],
};

function hasNullableFields(name) {
  return (
    name === "AgentccAPIKeyListItem" ||
    name.startsWith("SimulationEvidence") ||
    name.startsWith("AgentFixIssue") ||
    name.startsWith("RlUi") ||
    name in NULLABLE_REFS ||
    // A group with no root span in the window has no mean latency.
    name === "WhyAlsoMoved" ||
    name === "AgentFixEpochIssue" ||
    // The launch form's parts of an agent: a part it may change has no reason.
    name === "AgentFixLaunchSurface" ||
    // Only issue_epoch_measuring names an issue; every other refusal sends null.
    name === "AgentFixLaunchBlocked" ||
    // An unnumbered or unfinished run, an unversioned environment, a scenario
    // with no verdict or no evidence import.
    name === "AgentFixLaunchSourceRun" ||
    name === "AgentFixLaunchEnvironment" ||
    name === "AgentFixLaunchScenario" ||
    // An unnumbered version; an uploaded agent has no ref.
    name === "AgentFixAgent"
  );
}

// Orval reads readOnly from the property itself: it sets the readonly modifier and
// keeps the field out of request bodies. The null union carries readOnly (as
// normalizeSwaggerSchema does) and writeOnly, so wrapping a field keeps its direction.
// Orval also reads readOnly from an array or inline object schema to make its
// elements or properties readonly, so an array or inline object branch keeps it too.
function nullUnion(property) {
  const annotations = {};
  const branch = { ...property };
  const keepsReadOnly =
    !Object.hasOwn(branch, "$ref") &&
    (branch.type === "array" ||
      branch.type === "object" ||
      Object.hasOwn(branch, "properties"));
  for (const key of ["readOnly", "writeOnly"]) {
    if (Object.hasOwn(branch, key)) {
      annotations[key] = branch[key];
      if (!(key === "readOnly" && keepsReadOnly)) delete branch[key];
    }
  }
  return { ...annotations, anyOf: [branch, { type: "null" }] };
}

// A scalar field's x-nullable becomes a null union. A definition's own x-nullable
// only says how drf-yasg first met it, so it is dropped: the nested objects that are
// sent as null are the ones NULLABLE_REFS names.
export function withNullableFields(name, schema) {
  const fields = NULLABLE_REFS[name] || NULLABLE_FIELDS_ONLY[name] || [];
  if (!hasNullableFields(name) && !fields.length) return schema;
  const { "x-nullable": _definitionNullable, ...definition } = schema;
  const properties = hasNullableFields(name)
    ? Object.fromEntries(
        Object.entries(definition.properties || {}).map(([key, property]) => {
          const { "x-nullable": nullable, ...rest } = property;
          return [key, nullable === true ? nullUnion(rest) : rest];
        }),
      )
    : { ...definition.properties };
  for (const field of fields) {
    if (!properties[field]) {
      throw new Error(
        `${name}.${field} is not in the spec; update the nullable list`,
      );
    }
    // A scalar's own x-nullable may already have made it a null union above.
    if (!properties[field].anyOf?.some((one) => one.type === "null")) {
      const { "x-nullable": _fieldNullable, ...rest } = properties[field];
      properties[field] = nullUnion(rest);
    }
  }
  return { ...(hasNullableFields(name) ? definition : schema), properties };
}

// The Orval input transformer runs AFTER its validated Swagger-to-OpenAPI 3.1
// upgrade. Never insert native unions/null types into the Swagger 2 input, or
// disable validation to make a nonconforming input pass.
function normalizeManagementSpec(spec) {
  const featureRoute = (route) =>
    route.startsWith("/model-hub/skills/") ||
    route === "/tracer/trace/skill-projection/";
  // Only normalize definitions owned by Skills here. The target's existing
  // operations keep their reviewed nullability and generated-client guards.
  const featureSchemas = new Set();
  function visit(node) {
    if (!node || typeof node !== "object") return;
    const prefix = "#/components/schemas/";
    if (node.$ref?.startsWith(prefix)) {
      const name = node.$ref.slice(prefix.length);
      if (!featureSchemas.has(name)) {
        featureSchemas.add(name);
        visit(spec.components?.schemas?.[name]);
      }
    }
    Object.values(node).forEach(visit);
  }
  // These existing wire contracts exercise the same two boundary cases as
  // Skills: portable nullable unions and nullable objects with defaults. A
  // field-specific transform retains all the target's other schema overrides.
  const sharedNullableFields = {
    HarnessRunSummary: ["pass_rate", "trial_pass_rate", "graded_pass_rate"],
    TestExecutionItemResponse: [
      "pass_rate",
      "trial_pass_rate",
      "graded_pass_rate",
    ],
    AnalyticsSummary: ["pass_rate", "trial_pass_rate"],
    // Analytics rows are emitted with null rates when no calls are graded.
    Risk: ["pass_rate"],
    ReliabilityRow: ["pass_rate"],
    EvaluationSummary: ["pass_rate"],
    ProviderBreakdown: ["pass_rate"],
    ModalityBreakdown: ["pass_rate"],
    Trend: ["pass_rate"],
    SimulateRunV3CallsSummary: ["pass_rate"],
    PromptRunModelConfiguration: ["response_format", "model"],
    AutoReloadSettingsRequest: ["autoreload_maxcharge"],
    EvalTask: ["filters"],
    EvalTaskUpdateRequest: ["filters"],
    EvalTemplateDetailResponseResult: ["choices"],
  };
  function sharedSchema(name, schema) {
    const fields = sharedNullableFields[name];
    if (!fields) return schema;
    const properties = { ...schema.properties };
    for (const key of fields) {
      if (!properties[key]) throw new Error(`Missing ${name}.${key}`);
      properties[key] = normalizeSwaggerSchema(properties[key]);
    }
    return { ...schema, properties };
  }
  const paths = Object.fromEntries(
    Object.entries(spec.paths || {}).map(([route, item]) => {
      if (!featureRoute(route)) return [route, item];
      visit(item);
      return [route, normalizeSwaggerSchema(item)];
    }),
  );
  return {
    ...spec,
    paths,
    components: {
      ...spec.components,
      schemas: Object.fromEntries(
        Object.entries(spec.components?.schemas || {}).map(([name, schema]) => [
          name,
          name === "AttachmentImportRequest" ||
          name === "AttachmentImportResponse" ||
          name.startsWith("HostUpdateStatusResponse") ||
          // Export job results send explicit nulls for fields that do not apply to the job's state.
          name === "QueueExportJobResult" ||
          // Busy pauses have no measured row count; both the pause and its rows can be null.
          name === "MetricCalculationPaused" ||
          // A populated evaluation graph bucket may have no resolved verdict.
          name === "FetchGraphResponse" ||
          name.startsWith("AgentVersion") ||
          name.startsWith("StoredAgent") ||
          // Only an agent whose model is set by a setting has one, so most send null;
          // a setting found with no line sends null path and line.
          name === "StoredModelSource" ||
          // Only source agents carry tool-binding verdicts, and entries without a
          // source location send null path and line.
          name === "StoredToolBinding" ||
          name === "StoredToolBindingEntry" ||
          // Every non-ready source state sends kind and the ids as explicit null.
          name === "EvalLogSourceNavigation" ||
          // A log row sends explicit null for ids its source does not have.
          name === "EvalApiLogRowResponseResult" ||
          // A compare call's diff, its parts and the run detail's nullable fields.
          [
            "HarnessCompareCall",
            "HarnessCompareCallDiff",
            "HarnessCompareChange",
          ].includes(name)
            ? normalizeHostStatusSchema(schema)
            : featureSchemas.has(name) ||
                name.startsWith("Live") ||
                name.startsWith("SimulationRunGroup") ||
                name.startsWith("RunShare") ||
                name.startsWith("SharedRunReport") ||
                name.startsWith("RunCost") ||
                name.startsWith("RunResumePlan") ||
                name.startsWith("ResumePlanTrial") ||
                name.startsWith("RunByIdempotencyKey") ||
                name.startsWith("RunNotCreatedError") ||
                name === "HarnessRunPlanBlocker" ||
                name === "HarnessRunPlanReadinessLine"
              ? normalizeSwaggerSchema(schema)
              : sharedSchema(name, withNullableFields(name, schema)),
        ]),
      ),
    },
  };
}

const FORM_DATA_SCHEMA_KEYWORDS = [
  "minLength",
  "maxLength",
  "minimum",
  "maximum",
  "exclusiveMinimum",
  "exclusiveMaximum",
  "multipleOf",
  "pattern",
  "enum",
  "minItems",
  "maxItems",
  "uniqueItems",
  "default",
];

// Orval's Swagger 2 upgrade (@scalar/openapi-upgrader) keeps only a formData
// field's type, format and description, dropping array items and scalar bounds.
// Put those constraints back from the source Swagger 2 spec.
function withFormDataArrayItems(spec, swagger) {
  Object.entries(swagger.paths || {}).forEach(([pathName, pathSpec]) => {
    Object.entries(pathSpec || {}).forEach(([method, operation]) => {
      if (!HTTP_METHODS.has(method)) return;
      const content = spec.paths?.[pathName]?.[method]?.requestBody?.content;
      (operation.parameters || [])
        .filter((one) => one.in === "formData")
        .forEach((param) => {
          Object.values(content || {}).forEach((media) => {
            const field = media.schema?.properties?.[param.name];
            if (!field) return;
            if (field.type === "array" && !field.items && param.items) {
              field.items = param.items;
            }
            for (const key of FORM_DATA_SCHEMA_KEYWORDS) {
              if (param[key] !== undefined && field[key] === undefined) {
                field[key] = param[key];
              }
            }
          });
        });
    });
  });
  return spec;
}

function buildManagementApiSwagger(swagger) {
  const paths = {};
  const refs = new Set();

  Object.entries(swagger.paths || {}).forEach(([pathName, pathSpec]) => {
    const filteredSpec = {};
    Object.entries(pathSpec || {}).forEach(([method, operation]) => {
      if (method === "parameters" || HTTP_METHODS.has(method)) {
        filteredSpec[method] = operation;
        collectDefinitionRefs(operation, refs);
      }
    });
    paths[pathName] = filteredSpec;
  });

  const allRefs = resolveTransitiveDefinitions(swagger.definitions || {}, refs);
  const definitions = {};
  for (const ref of allRefs) {
    const name = ref.replace("#/definitions/", "");
    if (swagger.definitions?.[name])
      definitions[name] = swagger.definitions[name];
  }

  return {
    ...swagger,
    info: {
      ...(swagger.info || {}),
      title: `${swagger.info?.title || "Future AGI API"} - management contracts`,
    },
    paths,
    definitions,
  };
}

function snapshotGeneratedFiles() {
  if (!fs.existsSync(outputDir)) return new Map();
  return new Map(
    fs
      .readdirSync(outputDir)
      .filter((name) => name.endsWith(".ts"))
      .map((name) => {
        const filePath = path.join(outputDir, name);
        return [filePath, fs.readFileSync(filePath, "utf8")];
      }),
  );
}

function restoreSnapshot(snapshot) {
  fs.rmSync(outputDir, { recursive: true, force: true });
  fs.mkdirSync(outputDir, { recursive: true });
  for (const [filePath, content] of snapshot.entries()) {
    fs.mkdirSync(path.dirname(filePath), { recursive: true });
    fs.writeFileSync(filePath, content);
  }
}

function normalizeGeneratedFileEndings(outputDir) {
  if (!fs.existsSync(outputDir)) return;
  for (const name of fs.readdirSync(outputDir)) {
    if (!name.endsWith(".ts")) continue;
    const filePath = path.join(outputDir, name);
    const content = fs.readFileSync(filePath, "utf8");
    fs.writeFileSync(filePath, content.replace(/\n+$/u, "\n"));
  }
}

async function formatGeneratedFiles(outputDir) {
  if (!fs.existsSync(outputDir)) return;
  for (const name of fs.readdirSync(outputDir)) {
    if (!name.endsWith(".ts")) continue;
    const filePath = path.join(outputDir, name);
    const content = fs.readFileSync(filePath, "utf8");
    fs.writeFileSync(
      filePath,
      await prettier.format(content, { filepath: filePath }),
    );
  }
}

function normalizeGeneratedQueryParamSerialization(apiOutputPath) {
  if (!fs.existsSync(apiOutputPath)) return;
  const content = fs.readFileSync(apiOutputPath, "utf8");
  fs.writeFileSync(
    apiOutputPath,
    content.replaceAll(
      `if (value !== undefined) {
      normalizedParams.append(key, value === null ? 'null' : value.toString())
    }`,
      `if (Array.isArray(value)) {
      value
        .filter((item) => item !== undefined && item !== null)
        .forEach((item) => normalizedParams.append(key, item.toString()))
    } else if (value !== undefined && value !== null) {
      normalizedParams.append(key, value.toString())
    }`,
    ),
  );
}

async function runGeneration(schemaPath, swagger, outputDir, mutatorPath) {
  const apiOutputPath = path.join(outputDir, "api.ts");
  const zodOutputPath = path.join(outputDir, "api.zod.ts");
  fs.rmSync(outputDir, { recursive: true, force: true });
  fs.mkdirSync(outputDir, { recursive: true });
  const source = JSON.parse(fs.readFileSync(schemaPath, "utf8"));
  const transformer = (spec) =>
    normalizeManagementSpec(withFormDataArrayItems(spec, source));

  const baseOverride = {
    header: (info) => [
      "Auto-generated from the Django backend OpenAPI schema.",
      "To modify these types, update Django serializers/views, regenerate OpenAPI, then run:",
      "  yarn contracts:generate",
      "",
      ...(info?.title ? [info.title] : []),
      ...(info?.version ? [`OpenAPI spec version: ${info.version}`] : []),
    ],
    mutator: {
      path: mutatorPath,
      name: "apiMutator",
    },
    components: {
      schemas: { suffix: "Api" },
    },
  };

  await generate({
    input: {
      target: schemaPath,
      override: { transformer },
    },
    output: {
      target: apiOutputPath,
      mode: "split",
      client: "fetch",
      prettier: true,
      override: baseOverride,
    },
  });

  await generate({
    input: {
      target: schemaPath,
      override: { transformer },
    },
    output: {
      target: zodOutputPath,
      mode: "single",
      client: "zod",
      prettier: true,
      override: {
        header: baseOverride.header,
        components: baseOverride.components,
        // This endpoint is a closed public report, including both exact legacy
        // and complete restore alternatives. Do not change the permissive
        // generation semantics of unrelated, established API operations.
        operations: {
          "api_host-update-status_list": {
            zod: { strict: { response: true } },
          },
          // Their serializers are closed: the server refuses an unknown field.
          "simulate_api_harness-environments_versions_lock_version": {
            zod: { strict: { body: true } },
          },
          "simulate_api_harness-environments_versions_unlock_version": {
            zod: { strict: { body: true } },
          },
        },
        zod: {
          generate: {
            body: true,
            query: true,
            param: true,
            response: true,
            header: false,
          },
        },
      },
    },
  });

  // Orval can log a validation error without rejecting generate(). Treat
  // missing output as failure and let the caller restore the previous snapshot.
  for (const name of ["api.ts", "api.schemas.ts", "api.zod.ts"]) {
    if (!fs.existsSync(path.join(outputDir, name))) {
      throw new Error(`OpenAPI generation did not produce ${name}`);
    }
  }
  normalizeGeneratedQueryParamSerialization(apiOutputPath);

  // Post-processing for orval-narrow types.
  //
  // Long-term goal (tracked in TH-6029): emit standard JSON Schema `oneOf` and
  // `additionalProperties: true` from drf-yasg so orval generates these unions
  // and passthrough natively, and delete this whole block.
  //
  // Until then, every rewrite below MUST fail loudly if its anchor goes
  // missing. Silent no-op was the original concern on review — `assertReplace`
  // throws when the anchor isn't found (rename, docstring edit, whitespace
  // change), so a future refactor breaks the build instead of dropping the
  // union into `unknown`.
  function assertReplace(source, anchor, replacement, label) {
    const before = source;
    const after = source.replaceAll(anchor, replacement);
    if (after === before) {
      throw new Error(
        `Contract post-processing failed: anchor for "${label}" no longer matches. ` +
          `Either restore the anchor, or migrate to native oneOf / additionalProperties ` +
          `(TH-6029) and delete this rewrite.`,
      );
    }
    return after;
  }

  function assertReplaceRegex(source, pattern, replacement, label) {
    if (!pattern.test(source)) {
      throw new Error(
        `Contract post-processing failed: regex anchor for "${label}" no longer matches. ` +
          `Either restore the anchor, or migrate to native oneOf / additionalProperties ` +
          `(TH-6029) and delete this rewrite.`,
      );
    }
    return source.replace(pattern, replacement);
  }

  function assertReplaceInNamedBlock(
    source,
    declaration,
    anchor,
    replacement,
    label,
  ) {
    const start = source.indexOf(declaration);
    if (start < 0) {
      throw new Error(
        `Contract post-processing failed: declaration for "${label}" no longer matches.`,
      );
    }
    const nextExport = source.indexOf("\nexport ", start + declaration.length);
    const end = nextExport < 0 ? source.length : nextExport;
    const block = source.slice(start, end);
    const rewritten = block.replaceAll(anchor, replacement);
    if (rewritten === block) {
      throw new Error(
        `Contract post-processing failed: block anchor for "${label}" no longer matches.`,
      );
    }
    return source.slice(0, start) + rewritten + source.slice(end);
  }

  function assertReplaceRegexInNamedBlock(
    source,
    declaration,
    pattern,
    replacement,
    label,
  ) {
    const start = source.indexOf(declaration);
    if (start < 0) {
      throw new Error(
        `Contract post-processing failed: declaration for "${label}" no longer matches.`,
      );
    }
    const nextExport = source.indexOf("\nexport ", start + declaration.length);
    const end = nextExport < 0 ? source.length : nextExport;
    const block = source.slice(start, end);
    const rewritten = block.replace(pattern, replacement);
    if (rewritten === block) {
      throw new Error(
        `Contract post-processing failed: block regex anchor for "${label}" no longer matches.`,
      );
    }
    return source.slice(0, start) + rewritten + source.slice(end);
  }

  // The Fetch generator assumes browser Headers, but this mutator returns an
  // Axios response unchanged. Keep its envelope and header type truthful.
  let api = fs.readFileSync(apiOutputPath, "utf8");
  api = assertReplaceRegex(
    api,
    /import \{ apiMutator \} from ['"]\.\.\/\.\.\/api\/contracts\/openapi-mutator['"];?/,
    '$&\nimport type { ApiResponseHeaders } from "../../api/contracts/openapi-mutator";',
    "Axios response headers import",
  );
  api = assertReplaceRegex(
    api,
    /headers: Headers\b/g,
    "headers: ApiResponseHeaders",
    "Axios response headers",
  );
  fs.writeFileSync(apiOutputPath, attachmentTransport(api));

  const promptConfigNullableFields = Object.entries(
    swagger.definitions.PromptConfig.properties,
  )
    .filter(([, schema]) => schema["x-nullable"] === true)
    .map(([field]) => field);

  const interruptionNullableFields = {
    RunCallApi: ["avg_stop_time_after_interruption", "ai_interruption_count"],
    GroupAggregatesApi: [
      "avg_stop_time_after_interruption",
      "ai_interruptions",
    ],
  };
  // The Error Feed Traces tab sends null when nothing was measured, so the UI
  // shows "no data" instead of a fake zero.
  const tracesAggregatesNullableFields = ["avg_score", "avg_turns"];
  const voiceCallDetailNullableFields = [
    "provider_call_id",
    "phone_number",
    "customer_name",
    "call_id",
    "status",
    "started_at",
    "ended_at",
    "created_at",
    "duration_seconds",
    "recording_url",
    "stereo_recording_url",
    "cost_cents",
    "cost_breakdown",
    "error_message",
    "call_summary",
    "ended_reason",
    "overall_score",
    "response_time_ms",
    "response_time_seconds",
    "assistant_id",
    "assistant_phone_number",
    "call_type",
    "message_count",
    "transcript_available",
    "transcript",
    "messages",
    "analysis_data",
    "evaluation_data",
    "eval_rollup",
    "call_execution_id",
    "test_execution_id",
    "scenario_id",
    "scenario_name",
    "scenario_graph_id",
    "turn_count",
    "talk_ratio",
    "agent_talk_percentage",
    "bot_talk_pct",
    "user_talk_pct",
    "avg_agent_latency_ms",
    "user_wpm",
    "bot_wpm",
    "user_interruption_count",
    "ai_interruption_count",
  ];
  const schemasOutputPath = path.join(outputDir, "api.schemas.ts");
  if (fs.existsSync(schemasOutputPath)) {
    let schemas = deduplicateTypeAliases(
      fs.readFileSync(schemasOutputPath, "utf8"),
    );

    // Closed coverage objects are JSON values. Type aliases get TS's implicit
    // index signature; interfaces deliberately do not (declaration merging).
    // This changes neither the field types nor the row's JSON-only catchall.
    for (const typeName of ["CostCoverageApi", "CaptureCoverageApi"]) {
      schemas = assertReplaceRegex(
        schemas,
        new RegExp(`export interface ${typeName} \\{([^}]+)\\}`),
        `export type ${typeName} = {$1};`,
        `${typeName} implicit JSON index signature`,
      );
    }
    // Optional known keys can be absent, even when present additional keys must
    // be arrays. Preserve the value type instead of requiring optional fields.
    schemas = assertReplaceInNamedBlock(
      schemas,
      "export type ModelHubPerformanceTagDistributionCreate200Result =",
      "[key: string]: string[][]",
      "[key: string]: string[][] | undefined",
      "optional tag distribution keys",
    );
    for (const field of promptConfigNullableFields) {
      schemas = assertReplaceRegexInNamedBlock(
        schemas,
        "export interface PromptConfigApi {",
        new RegExp(`(^\\s*${field}\\??: [^;]+)(;)$`, "m"),
        "$1 | null$2",
        `PromptConfigApi.${field} nullable`,
      );
    }

    for (const [typeName, fields] of Object.entries(
      interruptionNullableFields,
    )) {
      for (const field of fields) {
        schemas = assertReplaceInNamedBlock(
          schemas,
          `export interface ${typeName} {`,
          `${field}: number;`,
          `${field}: number | null;`,
          `${typeName}.${field} nullable`,
        );
      }
    }

    // x-string-or-array: type aliases preceded by "Plain text string or array
    // of content-part objects." are generated as { [key: string]: unknown } but
    // must be string | unknown[]. Keyed off the description so any future
    // StringOrArrayField gets rewritten, not just MessageItemApiContent.
    schemas = assertReplaceRegex(
      schemas,
      /\/\*\*\n \* Plain text string or array of content-part objects\.\n \*\/\nexport type (\w+) = \{ \[key: string\]: unknown \};/g,
      "/**\n * Plain text string or array of content-part objects.\n */\nexport type $1 = string | unknown[];",
      "x-string-or-array TS aliases → string | unknown[]",
    );

    // x-string-or-object: type aliases preceded by "String or JSON object."
    // are generated as { [key: string]: unknown } but must be string | { ... }.
    schemas = assertReplaceRegex(
      schemas,
      /\/\*\*\n \* String or JSON object\.\n \*\/\nexport type (\w+) = \{ \[key: string\]: unknown \}( \| null)?;/g,
      "/**\n * String or JSON object.\n */\nexport type $1 = string | { [key: string]: unknown }$2;",
      "x-string-or-object TS aliases → string | object",
    );

    // These error-only x-string-or-object results have typed object branches.
    // Preserve Orval's generated fields instead of widening them to a record.
    // Error responses are emitted as TS models, not response Zod validators;
    // the runtime mapper already handles the extension on shaped definitions.
    schemas = assertReplace(
      schemas,
      "export type AccountsErrorResponseApiResult = {",
      "export type AccountsErrorResponseApiResult = string | {",
      "AccountsErrorResponseApiResult → string | typed account error",
    );
    schemas = assertReplace(
      schemas,
      "export interface GatewayHealthErrorResultApi {",
      "export type GatewayHealthErrorResultApi = string | {",
      "GatewayHealthErrorResultApi → string | typed probe result",
    );

    // Orval ignores x-json-value and narrows arbitrary JSON to object-only.
    // Define one recursive JSON type, then use it for every field carrying the
    // extension (including dynamic trace/span list row cells).
    schemas = assertReplace(
      schemas,
      `/**
 * Any valid JSON value.
 */
export type SpanAttributeTopValueApiValue = { [key: string]: unknown };`,
      `export type JsonValueApi =
  | string
  | number
  | boolean
  | null
  | JsonValueApi[]
  | { [key: string]: JsonValueApi };

/** @deprecated Use JsonValueApi. */
export type SpanAttributeJsonValueApi = JsonValueApi;

/**
 * Any valid JSON value.
 */
export type SpanAttributeTopValueApiValue = JsonValueApi;`,
      "declare recursive JSON TS type",
    );
    for (const jsonAlias of [
      "SpanAttributeValueApiValue",
      "TestEvalTemplateApiVariableKeys",
      "DashboardFilterValueOptionApiValue",
      "TraceSessionTableRowApiFirstMessage",
      "TraceSessionTableRowApiLastMessage",
      "TraceListTableRowApiTags",
      "TraceListTableRowApiInput",
      "TraceListTableRowApiOutput",
      "SpanListColumnConfigApiSettings",
      "SpanListColumnConfigApiChoicesMap",
      "SpanListColumnConfigApiAnnotators",
      "TraceObserveColumnConfigApiSettings",
      "TraceObserveColumnConfigApiChoicesMap",
      "TraceObserveColumnConfigApiAnnotators",
      "EvalRollupSpanApiValue",
      "EvalRollupEvalApiChoicesMap",
      "EvalRollupEvalApiAggregate",
      "EvidenceLabelApiValue",
      "HarnessStageOutputApiData",
      "ModelListEntryApiBestFor",
      "ModelListEntryApiUseCase",
      "ModelListEntryApiCutoff",
      "ModelListEntryApiRateLimits",
      "ModelListEntryApiLatency",
      "ModelListEntryApiPricing",
    ]) {
      schemas = assertReplace(
        schemas,
        `/**
 * Any valid JSON value.
 */
export type ${jsonAlias} = { [key: string]: unknown };`,
        `/**
 * Any valid JSON value.
 */
export type ${jsonAlias} = JsonValueApi;`,
        `${jsonAlias} → recursive JSON value`,
      );
    }

    // drf-yasg emits x-nullable for these SQL responses, but Orval drops it.
    // Keep rewrites scoped to the SQL declarations and fail if the source
    // shape changes; never hand-edit the generated client.
    for (const [name, field, type, optional] of [
      ["SQLExecutionApi", "finished_at", "string", false],
      ["SQLResultApi", "next_offset", "number", true],
      ["SQLEstimateSourceApi", "parts", "number", false],
      ["SQLEstimateSourceApi", "marks", "number", false],
      ["SQLEstimateSourceApi", "max_rows", "number", false],
      ["SQLEstimateApi", "exceeds_scan_bound", "boolean", false],
    ]) {
      const marker = optional ? "?" : "";
      schemas = assertReplaceInNamedBlock(
        schemas,
        `export interface ${name} {`,
        `${field}${marker}: ${type};`,
        `${field}${marker}: ${type} | null;`,
        `${name}.${field} nullable`,
      );
    }
    // A drafted scenario's fixture and door problem are any JSON the builder wrote, or
    // null when it wrote none.
    for (const jsonAlias of [
      "EvidenceDraftApiFixture",
      "EvidenceDraftApiDoorProblem",
    ]) {
      schemas = assertReplace(
        schemas,
        `export type ${jsonAlias} = { [key: string]: unknown } | null;`,
        `export type ${jsonAlias} = JsonValueApi;`,
        `${jsonAlias} → recursive JSON value`,
      );
    }
    schemas = assertReplace(
      schemas,
      "export type SQLResultApiRowsItemItem = { [key: string]: unknown };",
      "export type SQLResultApiRowsItemItem = JsonValueApi;",
      "SQL result cells support JSON scalars and null",
    );

    for (const rowType of [
      "TracePrototypeListResultApiTableItem",
      "SpanPrototypeListResultApiTableItem",
      "SpanObserveListResultApiTableItem",
      "TraceVoiceCallDetailResultApiTranscriptItem",
      "TraceVoiceCallDetailResultApiMessagesItem",
      "TraceVoiceCallDetailResultApiObservationSpanItem",
    ]) {
      schemas = assertReplace(
        schemas,
        `export type ${rowType} = {[key: string]: { [key: string]: unknown }};`,
        `export type ${rowType} = { [key: string]: JsonValueApi };`,
        `${rowType} → recursive JSON row`,
      );
    }

    for (const [type, fields] of [
      ["ModelListEntryApi", ["unavailable_reason", "logo_url"]],
      ["ModelListResponseApi", ["next", "previous"]],
    ]) {
      for (const field of fields) {
        schemas = assertReplaceInNamedBlock(
          schemas,
          `export interface ${type} {`,
          `${field}?: string;`,
          `${field}?: string | null;`,
          `${type}.${field} nullable`,
        );
      }
    }

    // Eval rollups use nullable JSON/scalar fields in the wire response. Keep
    // the generated TypeScript contract aligned with the DRF serializer rather
    // than requiring clients to pretend omitted values are never explicit null.
    for (const [field, type] of [
      ["value", "EvalRollupSpanApiValue"],
      ["explanation", "string"],
      ["status", "string"],
    ]) {
      schemas = assertReplaceInNamedBlock(
        schemas,
        "export interface EvalRollupSpanApi {",
        `${field}?: ${type};`,
        `${field}?: ${type} | null;`,
        `EvalRollupSpanApi.${field} nullable`,
      );
    }
    for (const [field, type] of [
      ["output_type", "string"],
      ["template_type", "string"],
      ["target_type", "EvalRollupEvalApiTargetType"],
      ["choices_map", "EvalRollupEvalApiChoicesMap"],
    ]) {
      schemas = assertReplaceInNamedBlock(
        schemas,
        "export interface EvalRollupEvalApi {",
        `${field}?: ${type};`,
        `${field}?: ${type} | null;`,
        `EvalRollupEvalApi.${field} nullable`,
      );
    }

    // Orval drops Swagger 2.0 x-nullable from generated TypeScript. Voice
    // detail deliberately returns null when a provider did not emit an
    // optional value or a computed metric could not be derived, so preserve
    // that wire contract in the generated client instead of lying to callers.
    for (const field of voiceCallDetailNullableFields) {
      schemas = assertReplaceRegexInNamedBlock(
        schemas,
        "export interface TraceVoiceCallDetailResultApi {",
        new RegExp(`(^\\s*${field}\\??: [^;]+)(;)$`, "m"),
        "$1 | null$2",
        `TraceVoiceCallDetailResultApi.${field} nullable`,
      );
    }

    schemas = assertReplaceInNamedBlock(
      schemas,
      "export interface SubGoalResultApi {",
      "passed: boolean;",
      "passed: boolean | null;",
      "SubGoalResultApi.passed nullable",
    );

    for (const field of tracesAggregatesNullableFields) {
      schemas = assertReplaceInNamedBlock(
        schemas,
        "export interface TracesAggregatesApi {",
        `${field}: number;`,
        `${field}: number | null;`,
        `TracesAggregatesApi.${field} nullable`,
      );
    }

    const columnConfigNullableFields = [
      ["group_by?: string;", "group_by?: string | null;"],
      ["output_type?: string;", "output_type?: string | null;"],
      ["reverse_output?: boolean;", "reverse_output?: boolean | null;"],
      [
        "annotation_label_type?: string;",
        "annotation_label_type?: string | null;",
      ],
      ["choices?: string[];", "choices?: (string | null)[] | null;"],
      ["eval_template_id?: string;", "eval_template_id?: string | null;"],
      ["source_field?: string;", "source_field?: string | null;"],
      ["parent_eval_id?: string;", "parent_eval_id?: string | null;"],
    ];
    for (const configType of [
      "SpanListColumnConfigApi",
      "TraceObserveColumnConfigApi",
    ]) {
      for (const [anchor, replacement] of columnConfigNullableFields) {
        schemas = assertReplaceInNamedBlock(
          schemas,
          `export interface ${configType} {`,
          anchor,
          replacement,
          `${configType} nullable ${anchor}`,
        );
      }
      // Non-eval columns serialize target_type as an explicit null.
      schemas = assertReplaceInNamedBlock(
        schemas,
        `export interface ${configType} {`,
        `target_type?: ${configType}TargetType;`,
        `target_type?: ${configType}TargetType | null;`,
        `${configType} nullable target_type`,
      );
    }

    // Orval also drops Swagger 2.0 x-nullable for the exact continuation
    // contracts. Null is the truthful terminal marker, while omission means
    // the optional legacy metadata was not returned at all.
    for (const [anchor, replacement] of [
      ["next_page_index?: number;", "next_page_index?: number | null;"],
      ["next_cursor?: string;", "next_cursor?: string | null;"],
    ]) {
      schemas = assertReplaceInNamedBlock(
        schemas,
        "export interface DatasetTableMetadataApi {",
        anchor,
        replacement,
        `DatasetTableMetadataApi nullable ${anchor}`,
      );
    }
    schemas = assertReplaceInNamedBlock(
      schemas,
      "export interface SimulationPreviewPageApi {",
      "next_cursor: string;",
      "next_cursor: string | null;",
      "SimulationPreviewPageApi.next_cursor nullable",
    );

    for (const [typeName, fields] of [
      ["DashboardFilterValuesResultApi", [["next_cursor", "string"]]],
      [
        "DashboardMetricsCatalogResultApi",
        [
          ["total", "number"],
          ["next_cursor", "string"],
        ],
      ],
    ]) {
      for (const [field, valueType] of fields) {
        schemas = assertReplaceInNamedBlock(
          schemas,
          `export interface ${typeName} {`,
          `${field}?: ${valueType};`,
          `${field}?: ${valueType} | null;`,
          `${typeName}.${field} nullable`,
        );
      }
    }

    // Orval drops Swagger 2.0 x-nullable: environment versions carry null labels
    // (unnumbered drafts), creators, origins, hashes, parents and pre-versioning
    // diffs. A draft item is a version item plus its editor (its parent and
    // default labels match the "label" anchor too).
    for (const [typeName, extra] of [
      ["HarnessVersionApi", []],
      ["HarnessDraftItemApi", [["last_edited_by", "HarnessVersionPersonApi"]]],
    ]) {
      for (const [field, valueType] of [
        ["label", "string"],
        ["created_by", "HarnessVersionPersonApi"],
        ["origin", "string"],
        ["source_kind?", `${typeName}SourceKind`],
        ["bundle_digest?", "string"],
        ["built_at?", "string"],
        ["hash", "string"],
        ["parent_id", "string"],
        ["derived_from_agent_version_id", "string"],
        ["scenario_count", "number"],
        ["source", `${typeName}Source`],
        ["prompt", "string"],
        ["preflight_status", "string"],
        ["preflight_report", `${typeName}PreflightReport`],
        ["preflighted_at", "string"],
        ["check_started_at", "string"],
        ["credential_names", "string[]"],
        ["required_variable_names", "string[]"],
        ["activation_outcome", "string"],
        ["requested_here", "boolean"],
        ["pickable", "boolean"],
        ["discardable", "boolean"],
        ["name", "string"],
        ["candidate_state", `${typeName}CandidateState`],
        ...extra,
      ]) {
        schemas = assertReplaceInNamedBlock(
          schemas,
          `export interface ${typeName} {`,
          `${field}: ${valueType};`,
          `${field}: ${valueType} | null;`,
          `${typeName}.${field} nullable`,
        );
      }
    }
    // A piece without unsaved changes has no draft; a Save names the parent it saw.
    // Validation and candidates are null until Validate has run.
    for (const [field, valueType] of [
      ["validation", "HarnessDraftValidationApi"],
      ["candidates", "HarnessCandidatesApi"],
    ]) {
      schemas = assertReplaceInNamedBlock(
        schemas,
        "export interface HarnessDraftsApi {",
        `${field}: ${valueType};`,
        `${field}: ${valueType} | null;`,
        `HarnessDraftsApi.${field} nullable`,
      );
    }
    for (const piece of ["environment", "suite"]) {
      schemas = assertReplaceInNamedBlock(
        schemas,
        "export interface HarnessDraftsApi {",
        `${piece}: HarnessDraftItemApi;`,
        `${piece}: HarnessDraftItemApi | null;`,
        `HarnessDraftsApi.${piece} nullable`,
      );
    }
    schemas = assertReplaceInNamedBlock(
      schemas,
      "export interface HarnessDraftSaveItemApi {",
      "expected_parent_id: string;",
      "expected_parent_id: string | null;",
      "HarnessDraftSaveItemApi.expected_parent_id nullable",
    );
    schemas = assertReplaceInNamedBlock(
      schemas,
      "export interface HarnessVersionDiffApi {",
      "diff: HarnessVersionDiffApiDiff;",
      "diff: HarnessVersionDiffApiDiff | null;",
      "HarnessVersionDiffApi.diff nullable",
    );
    schemas = assertReplaceInNamedBlock(
      schemas,
      "export interface HarnessVersionDiffApi {",
      "snapshot_diff?: HarnessVersionDiffApiSnapshotDiff;",
      "snapshot_diff?: HarnessVersionDiffApiSnapshotDiff | null;",
      "HarnessVersionDiffApi.snapshot_diff nullable",
    );
    // A move sends the default it saw, which is null for a piece without one.
    schemas = assertReplaceInNamedBlock(
      schemas,
      "export interface HarnessDefaultMoveApi {",
      "expected_default_id: string;",
      "expected_default_id: string | null;",
      "HarnessDefaultMoveApi.expected_default_id nullable",
    );
    // A run's pinned versions are null for a piece it has none of; a bundle-wide
    // warning names no piece; and the cache does not apply to an unassembled run.
    for (const piece of ["agent", "environment", "suite"]) {
      schemas = assertReplaceInNamedBlock(
        schemas,
        "export interface HarnessRunPinnedVersionsApi {",
        `${piece}: RunVersionLabelApi;`,
        `${piece}: RunVersionLabelApi | null;`,
        `HarnessRunPinnedVersionsApi.${piece} nullable`,
      );
      schemas = assertReplaceInNamedBlock(
        schemas,
        "export interface HarnessRunCreateApi {",
        `${piece}_version_id?: string;`,
        `${piece}_version_id?: string | null;`,
        `HarnessRunCreateApi.${piece}_version_id nullable`,
      );
    }
    // A run of the scenarios selected has no split and no locked version.
    for (const [field, valueType] of [
      ["split", "HarnessRunPinnedVersionsApiSplit"],
      ["locked_version", "RunLockedVersionLabelApi"],
    ]) {
      schemas = assertReplaceInNamedBlock(
        schemas,
        "export interface HarnessRunPinnedVersionsApi {",
        `${field}: ${valueType};`,
        `${field}: ${valueType} | null;`,
        `HarnessRunPinnedVersionsApi.${field} nullable`,
      );
    }
    // A verify that held back a sample names no locked version.
    schemas = assertReplaceInNamedBlock(
      schemas,
      "export interface HarnessVerifyResultApi {",
      "locked_version: RunLockedVersionLabelApi;",
      "locked_version: RunLockedVersionLabelApi | null;",
      "HarnessVerifyResultApi.locked_version nullable",
    );
    schemas = assertReplaceInNamedBlock(
      schemas,
      "export interface HarnessRunWarningApi {",
      "piece: HarnessRunWarningApiPiece;",
      "piece: HarnessRunWarningApiPiece | null;",
      "HarnessRunWarningApi.piece nullable",
    );
    schemas = assertReplaceInNamedBlock(
      schemas,
      "export interface HarnessRunPlanApi {",
      "bundle_cached: boolean;",
      "bundle_cached: boolean | null;",
      "HarnessRunPlanApi.bundle_cached nullable",
    );
    // A compare row's scenario-level columns are null when no call carries them.
    for (const field of [
      "persona: string;",
      "persona_details: PersonaDetailsApi;",
      "situation: string;",
      "ideal_outcome: string;",
    ]) {
      schemas = assertReplaceInNamedBlock(
        schemas,
        "export interface HarnessCompareRowApi {",
        field,
        field.replace(/;$/, " | null;"),
        `HarnessCompareRowApi.${field.split(":")[0].trim()} nullable`,
      );
    }
    // A run's version labels are null for an unnumbered version, and its pins null
    // when it has none.
    schemas = assertReplaceInNamedBlock(
      schemas,
      "export interface RunVersionLabelApi {",
      "readonly label?: string;",
      "readonly label?: string | null;",
      "RunVersionLabelApi.label nullable",
    );
    schemas = assertReplaceInNamedBlock(
      schemas,
      "export interface RunVersionLabelApi {",
      "readonly git_ref?: string;",
      "readonly git_ref?: string | null;",
      "RunVersionLabelApi.git_ref nullable",
    );
    schemas = assertReplaceInNamedBlock(
      schemas,
      "export interface RunVersionLabelApi {",
      "readonly commit_sha?: string;",
      "readonly commit_sha?: string | null;",
      "RunVersionLabelApi.commit_sha nullable",
    );
    // Orval drops Swagger 2.0 x-nullable: a nudge's versions, outcome and answer are
    // null until they apply, and a file's counts and reasons when unknown.
    for (const [typeName, fields] of [
      ["HarnessNudgeReplacementApi", [["trigger_label", "string"]]],
      [
        "HarnessNudgeFileApi",
        [
          ["previous_path", "string"],
          ["additions", "number"],
          ["deletions", "number"],
          ["patch_omitted", "string"],
        ],
      ],
      [
        "HarnessNudgeFactsApi",
        [
          ["files_total?", "number"],
          ["files_unavailable?", "string"],
          ["environment_diff?", "HarnessNudgeFactsApiEnvironmentDiff"],
          ["from_environment_version_id?", "string"],
        ],
      ],
      [
        "HarnessNudgeApi",
        [
          ["trigger_agent_version", "RunVersionLabelApi"],
          ["base_agent_version", "RunVersionLabelApi"],
          ["base_environment_version", "RunVersionLabelApi"],
          ["base_suite_version", "RunVersionLabelApi"],
          ["result_environment_version", "RunVersionLabelApi"],
          ["result_suite_version", "RunVersionLabelApi"],
          ["summary", "HarnessNudgeApiSummary"],
          ["error", "HarnessNudgeErrorApi"],
          ["closed_at", "string"],
          ["replaced_by", "HarnessNudgeReplacementApi"],
          ["card_message_id", "string"],
          ["answered_by", "HarnessVersionPersonApi"],
          ["answered_at", "string"],
        ],
      ],
    ]) {
      for (const [field, valueType] of fields) {
        schemas = assertReplaceInNamedBlock(
          schemas,
          `export interface ${typeName} {`,
          `${field}: ${valueType};`,
          `${field}: ${valueType} | null;`,
          `${typeName}.${field} nullable`,
        );
      }
    }
    for (const typeName of [
      "TestExecutionItemResponseApi",
      "RunExecutionApi",
    ]) {
      for (const field of [
        "environment_version",
        "suite_version",
        "pinned_agent_version",
      ]) {
        schemas = assertReplaceInNamedBlock(
          schemas,
          `export interface ${typeName} {`,
          `${field}?: RunVersionLabelApi;`,
          `${field}?: RunVersionLabelApi | null;`,
          `${typeName}.${field} nullable`,
        );
      }
      for (const field of [
        `split?: ${typeName}Split;`,
        "locked_version?: RunLockedVersionLabelApi;",
      ]) {
        schemas = assertReplaceInNamedBlock(
          schemas,
          `export interface ${typeName} {`,
          field,
          field.replace(/;$/, " | null;"),
          `${typeName}.${field.split("?")[0]} nullable`,
        );
      }
    }
    schemas = assertReplaceInNamedBlock(
      schemas,
      "export interface TestExecutionItemResponseApi {",
      "unfinished?: RunUnfinishedApi;",
      "unfinished?: RunUnfinishedApi | null;",
      "TestExecutionItemResponseApi.unfinished nullable",
    );

    for (const metadataType of [
      "SpanListMetadataApi",
      "TraceObserveListMetadataApi",
      "TraceSessionListMetadataApi",
    ]) {
      for (const field of [
        "total_rows_exact",
        "next_cursor",
        "next_cursor_fingerprint",
        "query_error_code",
      ]) {
        const valueType = field === "total_rows_exact" ? "number" : "string";
        schemas = assertReplaceInNamedBlock(
          schemas,
          `export interface ${metadataType} {`,
          `${field}?: ${valueType};`,
          `${field}?: ${valueType} | null;`,
          `${metadataType}.${field} nullable`,
        );
      }
    }

    for (const graphType of [
      "TraceAgentGraphNodeApi",
      "TraceAgentGraphEdgeApi",
    ]) {
      schemas = assertReplaceInNamedBlock(
        schemas,
        `export interface ${graphType} {`,
        "trace_count: number;",
        "trace_count: number | null;",
        `${graphType}.trace_count nullable`,
      );
    }

    for (const field of ["next", "previous"]) {
      schemas = assertReplaceInNamedBlock(
        schemas,
        "export interface TraceVoiceCallListResponseApi {",
        `${field}: number;`,
        `${field}: number | null;`,
        `TraceVoiceCallListResponseApi.${field} nullable`,
      );
    }
    schemas = assertReplaceInNamedBlock(
      schemas,
      "export interface TraceVoiceCallListResponseApi {",
      "next_cursor?: string;",
      "next_cursor?: string | null;",
      "TraceVoiceCallListResponseApi.next_cursor nullable",
    );
    schemas = assertReplaceInNamedBlock(
      schemas,
      "export interface TraceVoiceCallListResponseApi {",
      "next_cursor_fingerprint?: string;",
      "next_cursor_fingerprint?: string | null;",
      "TraceVoiceCallListResponseApi.next_cursor_fingerprint nullable",
    );
    schemas = assertReplaceInNamedBlock(
      schemas,
      "export interface QueueAddItemsResultApi {",
      "next_cursor?: string;",
      "next_cursor?: string | null;",
      "QueueAddItemsResultApi.next_cursor nullable",
    );
    schemas = assertReplaceInNamedBlock(
      schemas,
      "export interface QueueAddItemsResultApi {",
      "next_cursor_fingerprint?: string;",
      "next_cursor_fingerprint?: string | null;",
      "QueueAddItemsResultApi.next_cursor_fingerprint nullable",
    );

    for (const [field, valueType] of [
      ["session_id", "string"],
      ["session_name", "string"],
      ["project_id", "string"],
      ["start_time", "string"],
      ["end_time", "string"],
      ["created_at", "string"],
      ["duration", "number"],
      ["total_cost", "number"],
      ["total_tokens", "number"],
      ["total_traces_count", "number"],
      ["first_message", "TraceSessionTableRowApiFirstMessage"],
      ["last_message", "TraceSessionTableRowApiLastMessage"],
      ["user_id", "string"],
      ["user_id_type", "string"],
      ["user_id_hash", "string"],
    ]) {
      schemas = assertReplaceInNamedBlock(
        schemas,
        "export interface TraceSessionTableRowApi {",
        `${field}?: ${valueType};`,
        `${field}?: ${valueType} | null;`,
        `TraceSessionTableRowApi.${field} nullable`,
      );
    }
    schemas = assertReplaceInNamedBlock(
      schemas,
      "export interface TraceSessionTableRowApi {",
      "[key: string]: unknown;",
      "[key: string]: JsonValueApi | undefined;",
      "TraceSessionTableRowApi dynamic JSON values",
    );

    for (const [field, valueType] of [
      ["trace_id", "string"],
      ["project_id", "string"],
      ["trace_name", "string"],
      ["start_time", "string"],
      ["created_at", "string"],
      ["latency", "number"],
      ["status", "string"],
      ["node_type", "string"],
      ["model", "string"],
      ["provider", "string"],
      ["user_id", "string"],
      // Null for a trace in no session.
      ["session_id", "string"],
      ["cost", "number"],
      ["total_tokens", "number"],
      ["prompt_tokens", "number"],
      ["completion_tokens", "number"],
      ["tags", "TraceListTableRowApiTags"],
      ["input", "TraceListTableRowApiInput"],
      ["output", "TraceListTableRowApiOutput"],
    ]) {
      schemas = assertReplaceInNamedBlock(
        schemas,
        "export interface TraceListTableRowApi {",
        `${field}?: ${valueType};`,
        `${field}?: ${valueType} | null;`,
        `TraceListTableRowApi.${field} nullable`,
      );
    }
    schemas = assertReplaceInNamedBlock(
      schemas,
      "export interface TraceListTableRowApi {",
      "[key: string]: unknown;",
      "[key: string]: JsonValueApi | undefined;",
      "TraceListTableRowApi dynamic JSON values",
    );

    for (const [field, valueType] of [
      ["id", "string"],
      ["trace_id", "string"],
      ["project_id", "string"],
      ["call_id", "string"],
      ["phone_number", "string"],
      ["customer_name", "string"],
      ["status", "string"],
      ["call_type", "string"],
      ["ended_reason", "string"],
      ["call_summary", "string"],
      ["started_at", "string"],
      ["created_at", "string"],
      ["ended_at", "string"],
      ["duration_seconds", "number"],
      ["cost_cents", "number"],
    ]) {
      schemas = assertReplaceInNamedBlock(
        schemas,
        "export interface TraceVoiceCallRowApi {",
        `  ${field}?: ${valueType};`,
        `  ${field}?: ${valueType} | null;`,
        `TraceVoiceCallRowApi.${field} nullable`,
      );
    }
    schemas = assertReplaceInNamedBlock(
      schemas,
      "export interface TraceVoiceCallRowApi {",
      "[key: string]: unknown;",
      "[key: string]: JsonValueApi | undefined;",
      "TraceVoiceCallRowApi dynamic JSON values",
    );

    // A key that never expires syncs to the gateway with expires_at: null.
    schemas = assertReplaceInNamedBlock(
      schemas,
      "export interface APIKeyBulkItemApi {",
      "expires_at: string;",
      "expires_at: string | null;",
      "APIKeyBulkItemApi.expires_at nullable",
    );
    // An organization API key without expiry is created with, and returned
    // with, expires_at: null.
    for (const [type, anchor] of [
      ["CreateSecretKeyApi", "expires_at?: string;"],
      ["SecretKeyCreateResultApi", "expires_at: string;"],
      ["SecretKeyListItemApi", "expires_at: string;"],
    ]) {
      schemas = assertReplaceInNamedBlock(
        schemas,
        `export interface ${type} {`,
        anchor,
        anchor.replace("string;", "string | null;"),
        `${type}.expires_at nullable`,
      );
    }

    // The compact conversation record passes provider values on as they were
    // logged, and the times it computes are null when the provider gave none.
    schemas = assertReplaceRegex(
      schemas,
      /(export type Conversation(?:CallAgent|Call|Analysis|Latency|Turn)Api\w+ = )\{ \[key: string\]: unknown \};/g,
      "$1JsonValueApi;",
      "conversation record JSON values → recursive JSON value",
    );
    for (const field of ["Arguments", "Result", "Ok", "Error", "Refused"]) {
      const alias = `SimulationEvidenceToolApi${field}`;
      schemas = assertReplace(
        schemas,
        `export type ${alias} = { [key: string]: unknown } | null;`,
        `export type ${alias} = JsonValueApi;`,
        `${alias} → recursive JSON value`,
      );
    }
    schemas = assertReplace(
      schemas,
      "export type SimulationEvidenceCallApiPersona = {[key: string]: { [key: string]: unknown }} | null;",
      "export type SimulationEvidenceCallApiPersona = { [key: string]: JsonValueApi } | null;",
      "simulation persona → nullable JSON record",
    );
    for (const recordType of [
      "ConversationVariablesApiConfigured",
      "ConversationVariablesApiCollected",
      "ConversationAnalysisApiFlags",
      "EvalTaskDetailsEvalApiMapping",
      "EvalTaskDetailsEvalApiConfig",
    ]) {
      schemas = assertReplace(
        schemas,
        `export type ${recordType} = {[key: string]: { [key: string]: unknown }};`,
        `export type ${recordType} = { [key: string]: JsonValueApi };`,
        `${recordType} → recursive JSON values`,
      );
    }
    for (const [typeName, field] of [
      ["ConversationEvidenceRowApi", "end_time"],
      ["ConversationDossierApi", "agent_instructions"],
      ["ConversationCallApi", "duration_seconds"],
      ["ConversationTurnApi", "start"],
      ["ConversationTurnApi", "end"],
      ["ConversationTurnApi", "at"],
      // An evidence case's times and fingerprint are null when the source is
      // gone; an import from outside Observe has no project or agent version.
      ["EvidenceTurnApi", "at"],
      ["EvidenceImportCaseApi", "changed_since_import"],
      ["EvidenceImportCaseApi", "started_at"],
      ["EvidenceImportCaseApi", "ended_at"],
      // Only a case already imported elsewhere repeats one.
      ["EvidenceImportCaseApi", "duplicate_of"],
      ["EvidenceImportApi", "project_id"],
      ["EvidenceImportApi", "dataset_id"],
      ["EvidenceImportApi", "agent_version_id"],
      ["EvidenceDraftRefApi", "id"],
    ]) {
      schemas = assertReplaceRegexInNamedBlock(
        schemas,
        `export interface ${typeName} {`,
        new RegExp(`(^\\s*${field}\\??: [^;]+)(;)$`, "m"),
        "$1 | null$2",
        `${typeName}.${field} nullable`,
      );
    }

    // The relay carries heterogeneous notification objects, including nulls.
    schemas = assertReplaceInNamedBlock(
      schemas,
      "export type CallWebsocketRequestApiMessage =",
      "{ [key: string]: unknown }",
      "JsonValueApi",
      "CallWebsocketRequestApi.message JSON values",
    );
    schemas = assertReplaceRegexInNamedBlock(
      schemas,
      "export interface CallWebsocketRequestApi {",
      /export interface CallWebsocketRequestApi \{[\s\S]*?\n\}/,
      `export type CallWebsocketRequestApi = {
  message: string | CallWebsocketRequestApiMessage;
} & (
  | { send_to_uuid: true; uuid: string }
  | { send_to_uuid?: false; uuid?: string | null }
);`,
      "CallWebsocketRequestApi conditional target UUID",
    );

    // Orval drops x-nullable. Task list rows send null for a missing reason;
    // task details have legacy nullable fields and absent sampling policies.
    for (const [typeName, fields] of Object.entries({
      _EvalTaskListRowResponseApi: ["failure_reason"],
      EvalTaskApi: ["failure_reason"],
      EvalTaskLogsResultApi: [
        "start_time",
        "end_time",
        "status",
        "failure_reason",
        "run_type",
      ],
      EvalTaskDetailsResultApi: [
        "failure_reason",
        "name",
        "project_name",
        "status",
        "filters_applied",
        "spans_limit",
        "sampling_rate",
        "sampling_policy",
        "last_run",
        "run_type",
        "weekly_spend_limit_usd",
      ],
      SamplingWindowApi: ["end"],
      EvalTaskDetailsEvalApi: [
        "name",
        "template_id",
        "templateId",
        "model",
        "evalType",
        "templateType",
        "outputType",
      ],
    })) {
      for (const field of fields) {
        schemas = assertReplaceRegexInNamedBlock(
          schemas,
          `export interface ${typeName} {`,
          new RegExp(`(^\\s*(?:readonly )?${field}\\??: [^;]+)(;)$`, "m"),
          "$1 | null$2",
          `${typeName}.${field} nullable`,
        );
      }
    }

    fs.writeFileSync(schemasOutputPath, schemas);
  }

  if (fs.existsSync(zodOutputPath)) {
    let zod = fs.readFileSync(zodOutputPath, "utf8");

    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const CallWebsocketCreateBody =",
      /zod\.record\(zod\.string\(\), zod\.looseObject\(\{\n\n\}\)\.describe\('Any valid JSON value\.'\)\)/,
      "zod.union([zod.string(), zod.record(zod.string(), jsonValueSchema)])",
      "CallWebsocketCreateBody legacy text or object message",
    );
    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const CallWebsocketCreateBody =",
      /("uuid": zod\.string\(\)[^\n]*?)\.optional\(\)/,
      "$1.nullish()",
      "CallWebsocketCreateBody.uuid nullable",
    );
    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const CallWebsocketCreateBody =",
      /\}\)/,
      `}).refine((value) => !value.send_to_uuid || value.uuid != null, {
  path: ["uuid"], message: "A UUID is required for targeted delivery."
})`,
      "CallWebsocketCreateBody conditional target UUID",
    );

    for (const field of new Set(
      Object.values(interruptionNullableFields).flat(),
    )) {
      zod = assertReplaceInNamedBlock(
        zod,
        "export const SimulateV3TestExecutionCallsResponse =",
        `"${field}": zod.number()`,
        `"${field}": zod.number().nullable()`,
        `SimulateV3TestExecutionCallsResponse.${field} nullable`,
      );
    }

    // The same nullable version fields, in every list of the versions responses.
    const VERSIONS_RESPONSES = [
      "SimulateApiHarnessEnvironmentsVersionsResponse",
      "SimulateApiHarnessEnvironmentsVersionsMoveDefaultResponse",
      "SimulateApiHarnessEnvironmentsVersionsAgentDiscardAgentVersionResponse",
      "SimulateApiHarnessEnvironmentsVersionsLockVersionResponse",
      "SimulateApiHarnessEnvironmentsVersionsUnlockVersionResponse",
      "SimulateApiHarnessEnvironmentsDraftsResponse",
      "SimulateApiHarnessEnvironmentsDraftsSaveDraftsResponse",
    ];
    for (const [anchor, label] of [
      ['"label": zod.string().min(1)', "label"],
      ['"origin": zod.string().min(1)', "origin"],
      ['"bundle_digest": zod.string().min(1)', "bundle_digest"],
      ['"built_at": zod.iso.datetime({"offset":true})', "built_at"],
      ['"hash": zod.string().min(1)', "hash"],
      ['"parent_id": zod.uuid()', "parent_id"],
      [
        '"derived_from_agent_version_id": zod.uuid()',
        "derived_from_agent_version_id",
      ],
      ['"scenario_count": zod.number()', "scenario_count"],
      ['"preflight_status": zod.string().min(1)', "preflight_status"],
      [
        `"created_by": zod.object({
  "id": zod.string().min(1),
  "name": zod.string()
})`,
        "created_by",
      ],
    ]) {
      for (const response of VERSIONS_RESPONSES) {
        zod = assertReplaceInNamedBlock(
          zod,
          `export const ${response} =`,
          anchor,
          `${anchor}.nullable()`,
          `${response}.${label} nullable`,
        );
      }
    }
    // A locked version always has a label: undo the version rows' label rewrite on it, in
    // every versions response that carries locked versions (the drafts read carries none).
    // The label can sit anywhere among the locked version's fields (the serializer adds it
    // in get_fields, so it comes last), so match it at any position inside that one object.
    for (const response of VERSIONS_RESPONSES.filter(
      (name) => name !== "SimulateApiHarnessEnvironmentsDraftsResponse",
    )) {
      zod = assertReplaceRegexInNamedBlock(
        zod,
        `export const ${response} =`,
        /("locked_versions": zod\.array\(\s*zod\.object\(\{(?:(?!"label":)[^{}]|\{[^{}]*\})*"label": zod\.string\(\)\.min\(1\))\.nullable\(\)/,
        "$1",
        `${response}.locked_versions.label required`,
      );
    }
    // Only agent versions are checked, hold credentials or can be picked.
    for (const response of VERSIONS_RESPONSES) {
      for (const [pattern, label] of [
        [
          /("preflight_report": zod\.looseObject\(\{\s*\}\)(?:\.describe\([^)]*\))?)/g,
          "preflight_report",
        ],
        [
          /("preflighted_at": zod\.iso\.datetime\(\{[^}]*\}\))/g,
          "preflighted_at",
        ],
        [
          /("check_started_at": zod\.iso\.datetime\(\{[^}]*\}\)(?:\.describe\([^)]*\))?)/g,
          "check_started_at",
        ],
        [
          /("credential_names": zod\.array\(zod\.string\(\)\.min\(1\)\)(?:\.describe\([^)]*\))?)/g,
          "credential_names",
        ],
        [
          /("required_variable_names": zod\.array\(zod\.string\(\)\.min\(1\)\)(?:\.describe\([^)]*\))?)/g,
          "required_variable_names",
        ],
        [
          /("activation_outcome": zod\.string\(\)\.min\(1\)(?:\.describe\([^)]*\))?)/g,
          "activation_outcome",
        ],
        [
          /("requested_here": zod\.boolean\(\)(?:\.describe\([^)]*\))?)/g,
          "requested_here",
        ],
        [/("pickable": zod\.boolean\(\)(?:\.describe\([^)]*\))?)/g, "pickable"],
        [
          /("source": zod\.looseObject\(\{\s*\}\)(?:\.describe\([^)]*\))?)/g,
          "source",
        ],
        [/("prompt": zod\.string\(\)(?:\.describe\([^)]*\))?)/g, "prompt"],
        [
          /("discardable": zod\.boolean\(\)(?:\.describe\([^)]*\))?)/g,
          "discardable",
        ],
        [/("name": zod\.string\(\)\.min\(1\)\.describe\([^)]*\))/g, "name"],
        [
          /("candidate_state": zod\.enum\(\[[^\]]*\]\)(?:\.describe\([^)]*\))?)/g,
          "candidate_state",
        ],
        [
          /("source_kind": zod\.enum\(\[[^\]]*\]\)(?:\.describe\([^)]*\))?)/g,
          "source_kind",
        ],
      ]) {
        zod = assertReplaceRegexInNamedBlock(
          zod,
          `export const ${response} =`,
          pattern,
          "$1.nullable()",
          `${response}.${label} nullable`,
        );
      }
    }
    // A draft item adds its editor and labels; a piece without a draft is null, and a
    // Save names the parent it saw, null for none.
    const draftsResponse =
      "export const SimulateApiHarnessEnvironmentsDraftsResponse =";
    for (const [anchor, label] of [
      ['"parent_label": zod.string().min(1)', "parent_label"],
      ['"default_label": zod.string().min(1)', "default_label"],
      [
        `"last_edited_by": zod.object({
  "id": zod.string().min(1),
  "name": zod.string()
})`,
        "last_edited_by",
      ],
    ]) {
      zod = assertReplaceInNamedBlock(
        zod,
        draftsResponse,
        anchor,
        `${anchor}.nullable()`,
        `SimulateApiHarnessEnvironmentsDraftsResponse.${label} nullable`,
      );
    }
    zod = assertReplaceRegexInNamedBlock(
      zod,
      draftsResponse,
      /("(?:environment|suite)": zod\.object\(\{(?:[^{}]|\{(?:[^{}]|\{[^{}]*\})*\})*\}\))/g,
      "$1.nullable()",
      "SimulateApiHarnessEnvironmentsDraftsResponse.pieces nullable",
    );
    zod = assertReplaceRegexInNamedBlock(
      zod,
      draftsResponse,
      /("(?:validation|candidates)": zod\.object\(\{(?:[^{}]|\{(?:[^{}]|\{(?:[^{}]|\{[^{}]*\})*\})*\})*\}\)(?:\.describe\([^)]*\))?)/g,
      "$1.nullable()",
      "SimulateApiHarnessEnvironmentsDraftsResponse.validation and candidates nullable",
    );
    zod = assertReplaceInNamedBlock(
      zod,
      "export const SimulateApiHarnessEnvironmentsDraftsSaveDraftsBody =",
      '"expected_parent_id": zod.uuid()',
      '"expected_parent_id": zod.uuid().nullable()',
      "SimulateApiHarnessEnvironmentsDraftsSaveDraftsBody.expected_parent_id nullable",
    );
    zod = assertReplaceInNamedBlock(
      zod,
      "export const SimulateApiHarnessEnvironmentsVersionsMoveDefaultBody =",
      '"expected_default_id": zod.uuid()',
      '"expected_default_id": zod.uuid().nullable()',
      "SimulateApiHarnessEnvironmentsVersionsMoveDefaultBody.expected_default_id nullable",
    );
    zod = assertReplaceInNamedBlock(
      zod,
      "export const SimulateApiHarnessEnvironmentsVersionsVersionDiffResponse =",
      `"diff": zod.looseObject({

})`,
      `"diff": zod.looseObject({

}).nullable()`,
      "SimulateApiHarnessEnvironmentsVersionsVersionDiffResponse.diff nullable",
    );
    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const SimulateApiHarnessEnvironmentsVersionsVersionDiffResponse =",
      /("snapshot_diff": zod\.looseObject\(\{\s*\}\))\.optional\(\)/g,
      "$1.nullish()",
      "SimulateApiHarnessEnvironmentsVersionsVersionDiffResponse.snapshot_diff nullable",
    );
    // The same nullable run-plan fields, and picks a run may send as null.
    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const SimulateApiHarnessEnvironmentsRunPlanResponse =",
      /("(?:agent|environment|suite|locked_version)": zod\.object\(\{[^{}]*\}\))/g,
      "$1.nullable()",
      "SimulateApiHarnessEnvironmentsRunPlanResponse.versions nullable",
    );
    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const SimulateApiHarnessEnvironmentsVerifyDetailResponse =",
      /("locked_version": zod\.object\(\{[^{}]*\}\))/g,
      "$1.nullable()",
      "SimulateApiHarnessEnvironmentsVerifyDetailResponse.locked_version nullable",
    );
    for (const [anchor, label] of [
      ['"label": zod.string().min(1).optional()', "label"],
      [`"piece": zod.enum(['agent', 'environment', 'suite'])`, "piece"],
      ['"bundle_cached": zod.boolean()', "bundle_cached"],
      [`"split": zod.enum(['train', 'test'])`, "split"],
      [
        `"blocked_code": zod.enum(['production_only', 'all_cases_blocked'])`,
        "blocked_code",
      ],
    ]) {
      zod = assertReplaceInNamedBlock(
        zod,
        "export const SimulateApiHarnessEnvironmentsRunPlanResponse =",
        anchor,
        anchor.endsWith(".optional()")
          ? anchor.replace(/\.optional\(\)$/, ".nullish()")
          : `${anchor}.nullable()`,
        `SimulateApiHarnessEnvironmentsRunPlanResponse.${label} nullable`,
      );
    }
    // The same nullable compare row columns; only the row's own, not its calls'.
    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const SimulateApiHarnessEnvironmentsCompareRunsResponse =",
      /("use_case": zod\.string\(\)\.min\(1\),\s*"persona": zod\.string\(\)\.min\(1\))(,\s*"persona_details": zod\.object\(\{[^{}]*\}\))(,\s*"situation": zod\.string\(\)\.min\(1\))(,\s*"ideal_outcome": zod\.string\(\)\.min\(1\))/,
      "$1.nullable()$2.nullable()$3.nullable()$4.nullable()",
      "SimulateApiHarnessEnvironmentsCompareRunsResponse row columns nullable",
    );
    for (const response of [
      "SimulateRunTestsExecutionsListResponse",
      "SimulateV3TestExecutionCallsResponse",
      "SimulateApiHarnessEnvironmentsCompareRunsResponse",
    ]) {
      zod = assertReplaceRegexInNamedBlock(
        zod,
        `export const ${response} = zod.object({`,
        /("(?:environment_version|suite_version|pinned_agent_version)": zod\.object\(\{[^{}]*"label": zod\.string\(\)\.min\(1\))\.optional\(\)([^{}]*\}\))\.optional\(\)/g,
        "$1.nullish()$2.nullish()",
        `${response} run versions nullable`,
      );
      zod = assertReplaceRegexInNamedBlock(
        zod,
        `export const ${response} = zod.object({`,
        /("split": zod\.enum\(\['train', 'test'\]\)|"locked_version": zod\.object\(\{[^{}]*\}\))\.optional\(\)/g,
        "$1.nullish()",
        `${response} split and locked version nullable`,
      );
    }
    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const SimulateRunTestsExecutionsListResponse = zod.object({",
      /("unfinished": zod\.object\(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}\))\.optional\(\)/,
      "$1.nullish()",
      "SimulateRunTestsExecutionsListResponse unfinished nullable",
    );
    // The same nullable nudge fields.
    for (const response of [
      "SimulateApiHarnessEnvironmentsNudgesResponseItem",
      "SimulateApiHarnessEnvironmentsNudgesAnswerNudgeResponse",
      "SimulateApiHarnessEnvironmentsNudgesStopNudgeResponse",
    ]) {
      for (const [pattern, label] of [
        [
          /("(?:label|trigger_label|previous_path|patch_omitted|files_unavailable)": zod\.string\(\)\.min\(1\))/g,
          "texts",
        ],
        [/("(?:additions|deletions|files_total)": zod\.number\(\))/g, "counts"],
        [
          /("(?:environment_diff|summary)": zod\.looseObject\(\{\s*\}\))/g,
          "documents",
        ],
        [
          /("(?:from_environment_version_id|card_message_id)": zod\.uuid\(\))/g,
          "ids",
        ],
        [
          // One level of nesting: an error's problems are objects too.
          /("(?:trigger_agent_version|base_agent_version|base_environment_version|base_suite_version|result_environment_version|result_suite_version|replaced_by|error|answered_by)": zod\.object\(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}\))/g,
          "objects",
        ],
        [
          /("(?:closed_at|answered_at)": zod\.iso\.datetime\(\{[^}]*\}\))/g,
          "times",
        ],
      ]) {
        zod = assertReplaceRegexInNamedBlock(
          zod,
          `export const ${response} =`,
          pattern,
          "$1.nullable()",
          `${response}.${label} nullable`,
        );
      }
    }
    for (const body of [
      "SimulateApiHarnessEnvironmentsRunBody",
      "SimulateApiHarnessJobsRunsBody",
    ]) {
      zod = assertReplaceRegexInNamedBlock(
        zod,
        `export const ${body} = zod.object({`,
        /("(?:agent|environment|suite)_version_id": zod\.uuid\(\))\.optional\(\)/g,
        "$1.nullish()",
        `${body} version picks nullable`,
      );
    }
    // The shared read of an issue's Traces tab sends the same two fields.
    for (const response of [
      "TracerFeedIssuesTracesListResponse",
      "TracerSharedReadResponse",
    ]) {
      for (const field of tracesAggregatesNullableFields) {
        zod = assertReplaceInNamedBlock(
          zod,
          `export const ${response} =`,
          `"${field}": zod.number()`,
          `"${field}": zod.number().nullable()`,
          `${response}.${field} nullable`,
        );
      }
    }

    zod = assertReplace(
      zod,
      `import * as zod from 'zod';`,
      `import * as zod from 'zod';

type JsonValue =
  | string
  | number
  | boolean
  | null
  | JsonValue[]
  | { [key: string]: JsonValue };

const jsonValueSchema: zod.ZodType<JsonValue> =
  zod.lazy(() =>
    zod.union([
      zod.string(),
      zod.number(),
      zod.boolean(),
      zod.null(),
      zod.array(jsonValueSchema),
      zod.record(zod.string(), jsonValueSchema),
    ]),
  );`,
      "recursive JSON zod schema",
    );
    zod = assertReplaceRegex(
      zod,
      /(export const ApiTracesSpanAttributeDetailListResponse = zod\.object\(\{[\s\S]*?"top_values": zod\.array\(zod\.object\(\{\n {2}"value": )zod\.looseObject\(\{\n\n\}\)\.describe\('Any valid JSON value\.'\),/,
      "$1jsonValueSchema.describe('Any valid JSON value.'),",
      "SpanAttributeTopValue zod value → recursive JSON value",
    );
    zod = assertReplaceRegex(
      zod,
      /(export const ApiTracesSpanAttributeValuesListResponse = zod\.object\(\{[\s\S]*?"result": zod\.array\(zod\.object\(\{\n {2}"value": )zod\.looseObject\(\{\n\n\}\)\.describe\('Any valid JSON value\.'\),/,
      "$1jsonValueSchema.describe('Any valid JSON value.'),",
      "SpanAttributeValue zod value → recursive JSON value",
    );
    zod = assertReplaceRegex(
      zod,
      /(export const TracerDashboardFilterValuesResponse = zod\.object\(\{[\s\S]*?"values": zod\.array\(zod\.object\(\{\n {2}"value": )zod\.looseObject\(\{\n\n\}\)\.describe\('Any valid JSON value\.'\),/,
      "$1jsonValueSchema.describe('Any valid JSON value.'),",
      "DashboardFilterValueOption zod value → recursive JSON value",
    );

    for (const responseName of [
      "SimulateApiHarnessJobsListResponseItem",
      "SimulateApiHarnessJobsReadResponse",
      "SimulateApiHarnessJobsCancelResponse",
    ]) {
      zod = assertReplaceRegexInNamedBlock(
        zod,
        `export const ${responseName} = zod.object({`,
        /("stage_outputs": zod\.array\(zod\.object\(\{[^}]*"data": )zod\.looseObject\(\{\s*\}\)(?=\.describe\('Any valid JSON value\.'\))/,
        "$1jsonValueSchema",
        `${responseName}.stage_outputs data → recursive JSON value`,
      );
    }

    // Both detail endpoints expose the same typed rollup. Scope scalar
    // rewrites to that property so provider-level fields keep their own rules.
    for (const responseName of [
      "TracerTraceReadResponse",
      "TracerTraceVoiceCallDetailResponse",
    ]) {
      const declaration = `export const ${responseName} = zod.object({`;
      zod = assertReplaceRegexInNamedBlock(
        zod,
        declaration,
        /zod\.looseObject\(\{\n\n\}\)(?=(?:\.(?:optional|nullish|nullable)\(\)|\.default\([^)]*\))*\.describe\('Any valid JSON value\.'\))/g,
        "jsonValueSchema",
        `${responseName} JSON values → recursive JSON value`,
      );
      for (const [field, pattern] of [
        ["output_type", "zod\\.string\\(\\)\\.min\\(1\\)"],
        ["template_type", "zod\\.string\\(\\)\\.min\\(1\\)"],
        ["target_type", "zod\\.enum\\(\\['span', 'trace'\\]\\)"],
        ["explanation", "zod\\.string\\(\\)\\.min\\(1\\)"],
        ["status", "zod\\.string\\(\\)\\.min\\(1\\)"],
      ]) {
        zod = assertReplaceRegexInNamedBlock(
          zod,
          declaration,
          new RegExp(
            `("eval_rollup": zod\\.object\\(\\{[\\s\\S]*?"${field}": ${pattern})\\.optional\\(\\)`,
          ),
          "$1.nullish()",
          `${responseName} eval rollup ${field} nullable`,
        );
      }
    }
    zod = assertReplaceInNamedBlock(
      zod,
      "export const TracerTraceVoiceCallDetailResponse = zod.object({",
      '"error": zod.boolean().optional()\n}).optional(),',
      '"error": zod.boolean().optional()\n}).nullish(),',
      "TracerTraceVoiceCallDetailResponse.eval_rollup nullable",
    );

    const modelListResponse =
      "export const ModelHubApiModelsListListResponse = zod.object({";
    for (const [field, schema] of [
      ["next", "zod.string()"],
      ["previous", "zod.string()"],
      ["logo_url", "zod.string()"],
      ["unavailable_reason", "zod.string().min(1)"],
    ]) {
      zod = assertReplaceInNamedBlock(
        zod,
        modelListResponse,
        `"${field}": ${schema}.optional()`,
        `"${field}": ${schema}.nullish()`,
        `ModelHubApiModelsListListResponse.${field} nullable`,
      );
    }

    zod = assertReplaceRegexInNamedBlock(
      zod,
      modelListResponse,
      /zod\.looseObject\(\{\n\n\}\)(?=(?:\.(?:optional|nullish|nullable)\(\)|\.default\([^)]*\))*\.describe\('Any valid JSON value\.'\))/g,
      "jsonValueSchema",
      "ModelHubApiModelsListListResponse provider metadata → JSON value",
    );

    const listResponseExports = [
      "TracerTraceListTracesResponse",
      "TracerTraceListTracesOfSessionResponse",
      "TracerTraceSessionListSessionsResponse",
      "TracerObservationSpanListSpansResponse",
      "TracerObservationSpanListSpansObserveResponse",
      "TracerTraceListVoiceCallsResponse",
    ];
    for (const exportName of listResponseExports) {
      zod = assertReplaceRegexInNamedBlock(
        zod,
        `export const ${exportName} = zod.object({`,
        /zod\.looseObject\(\{\n\n\}\)(?=(?:\.(?:optional|nullish|nullable)\(\)|\.default\([^)]*\))*\.describe\('Any valid JSON value\.'\))/g,
        "jsonValueSchema",
        `${exportName} JSON cells → recursive JSON value`,
      );
    }
    const conversationEvidenceResponse =
      "export const TracerInternalErrorFeedV2AttemptsConversationEvidenceCreateResponse = zod.object({";
    zod = assertReplaceRegexInNamedBlock(
      zod,
      conversationEvidenceResponse,
      /zod\.looseObject\(\{\n\n\}\)(?=(?:\.(?:optional|nullish|nullable)\(\)|\.default\([^)]*\))*\.describe\('Any valid JSON value\.'\))/g,
      "jsonValueSchema",
      "conversation evidence JSON values → recursive JSON value",
    );
    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const TracerInternalErrorFeedV2AttemptsSimulationEvidenceCreateResponse = zod.object({",
      /zod\.looseObject\(\{\n\n\}\)(?=(?:\.(?:optional|nullish|nullable)\(\)|\.default\([^)]*\))*\.describe\('Any valid JSON value\.'\))/g,
      "jsonValueSchema",
      "simulation evidence JSON values → recursive JSON value",
    );
    for (const [anchor, label] of [
      [/("end_time": zod\.iso\.datetime\([^)]*\))/, "end_time"],
      [/("agent_instructions": zod\.string\(\))/, "agent_instructions"],
      [/("duration_seconds": zod\.number\(\))/, "duration_seconds"],
      [/("start": zod\.number\(\))/, "turn start"],
      [/("end": zod\.number\(\))/, "turn end"],
      [/("at": zod\.number\(\))/, "turn at"],
    ]) {
      zod = assertReplaceRegexInNamedBlock(
        zod,
        conversationEvidenceResponse,
        anchor,
        "$1.nullable()",
        `conversation evidence ${label} nullable`,
      );
    }

    // An evidence import (alone, or inside Add's answer) has label values of any
    // JSON, and case times, fingerprint, project and agent version that can be
    // null. A case's turns come before its tool calls, so the first "at" in the
    // block is the turn's.
    for (const evidenceImportResponse of [
      "export const SimulateApiHarnessEnvironmentsEvidenceImportResponse = zod.object({",
      "export const SimulateApiHarnessEnvironmentsEvidenceImportsAddEvidenceCasesResponse = zod.object({",
      // A Run Epoch from an issue carries its import for the review.
      "export const SimulateApiAgentFixIssuesReadResponse = zod.object({",
      "export const SimulateApiAgentFixIssuesStopResponse = zod.object({",
    ]) {
      zod = assertReplaceRegexInNamedBlock(
        zod,
        evidenceImportResponse,
        /zod\.looseObject\(\{\n\n\}\)(?=(?:\.(?:optional|nullish|nullable)\(\)|\.default\([^)]*\))*\.describe\('Any valid JSON value\.'\))/g,
        "jsonValueSchema",
        "evidence label values → recursive JSON value",
      );
      for (const [anchor, label] of [
        [/("project_id": zod\.uuid\(\))/, "project_id"],
        [/("dataset_id": zod\.uuid\(\))/, "dataset_id"],
        [/("agent_version_id": zod\.uuid\(\))/, "agent_version_id"],
        [/("changed_since_import": zod\.boolean\(\))/, "changed_since_import"],
        [/("started_at": zod\.iso\.datetime\([^)]*\))/, "started_at"],
        [/("ended_at": zod\.iso\.datetime\([^)]*\))/, "ended_at"],
        [/("duplicate_of": zod\.object\(\{[^{}]*\}\))/, "duplicate_of"],
        [/("at": zod\.iso\.datetime\([^)]*\))/, "turn at"],
      ]) {
        zod = assertReplaceRegexInNamedBlock(
          zod,
          evidenceImportResponse,
          anchor,
          "$1.nullable()",
          `evidence import ${label} nullable`,
        );
      }
    }
    // A case's draft holds the builder's fixture and door problem as any JSON, or null.
    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const SimulateApiHarnessEnvironmentsEvidenceImportCaseResponse = zod.object({",
      /zod\.looseObject\(\{\n\n\}\)(?=(?:\.(?:optional|nullish|nullable)\(\)|\.default\([^)]*\))*\.describe\('Any valid JSON value\.'\))/g,
      "jsonValueSchema",
      "evidence case draft JSON values → recursive JSON value",
    );
    // Add sends a null draft id for a piece with no open draft.
    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const SimulateApiHarnessEnvironmentsEvidenceImportsAddEvidenceCasesBody = zod.object({",
      /("id": zod\.uuid\(\))/g,
      "$1.nullable()",
      "evidence Add draft ids nullable",
    );

    for (const responseName of [
      "ModelHubDevelopsGetDatasetTableListResponse",
      "ModelHubDevelopsGetExperimentDatasetTableListResponse",
    ]) {
      zod = assertReplaceInNamedBlock(
        zod,
        `export const ${responseName} = zod.object({`,
        "zod.number().optional().describe('Next zero-based page index, or null at exact exhaustion.')",
        "zod.number().nullish().describe('Next zero-based page index, or null at exact exhaustion.')",
        `${responseName}.next_page_index nullable`,
      );
      zod = assertReplaceInNamedBlock(
        zod,
        `export const ${responseName} = zod.object({`,
        "zod.string().min(1).optional().describe('Signed exact continuation cursor, or null at exhaustion.')",
        "zod.string().min(1).nullish().describe('Signed exact continuation cursor, or null at exhaustion.')",
        `${responseName}.next_cursor nullable`,
      );
    }
    for (const responseName of [
      "SimulateRunTestsPreviewExecutionsListResponse",
      "SimulateTestExecutionsPreviewCallsListResponse",
    ]) {
      zod = assertReplaceInNamedBlock(
        zod,
        `export const ${responseName} = zod.object({`,
        '"next_cursor": zod.string().min(1),',
        '"next_cursor": zod.string().min(1).nullable(),',
        `${responseName}.next_cursor nullable`,
      );
    }

    for (const responseName of [
      "SimulateV3CallExecutionDetailResponse",
      "SimulateV3TestExecutionCallsResponse",
    ]) {
      zod = assertReplaceRegexInNamedBlock(
        zod,
        `export const ${responseName} = zod.object({`,
        /("sub_goal_results": zod\.array\(zod\.object\(\{[\s\S]*?"passed": )zod\.boolean\(\)/,
        "$1zod.boolean().nullable()",
        `${responseName}.sub_goal_results.passed nullable`,
      );
    }

    // As with the generated TypeScript model above, Orval ignores Swagger
    // 2.0 x-nullable. Keep the generated runtime parser aligned with the
    // provider-normalized response so legitimate nulls do not blank the
    // detail drawer.
    for (const [anchor, replacement] of [
      [
        '"provider_call_id": zod.string().min(1),',
        '"provider_call_id": zod.string().min(1).nullable(),',
      ],
      [
        '"phone_number": zod.string().min(1).optional(),',
        '"phone_number": zod.string().min(1).nullish(),',
      ],
      [
        '"customer_name": zod.string().min(1).optional(),',
        '"customer_name": zod.string().min(1).nullish(),',
      ],
      [
        '"call_id": zod.string().min(1).optional(),',
        '"call_id": zod.string().min(1).nullish(),',
      ],
      [
        '"status": zod.string().min(1).optional(),',
        '"status": zod.string().min(1).nullish(),',
      ],
      [
        '"started_at": zod.string().min(1).optional(),',
        '"started_at": zod.string().min(1).nullish(),',
      ],
      [
        '"ended_at": zod.string().min(1).optional(),',
        '"ended_at": zod.string().min(1).nullish(),',
      ],
      [
        '"created_at": zod.string().min(1).optional(),',
        '"created_at": zod.string().min(1).nullish(),',
      ],
      [
        '"duration_seconds": zod.number().optional(),',
        '"duration_seconds": zod.number().nullish(),',
      ],
      [
        '"recording_url": zod.string().optional(),',
        '"recording_url": zod.string().nullish(),',
      ],
      [
        '"stereo_recording_url": zod.string().min(1).optional(),',
        '"stereo_recording_url": zod.string().min(1).nullish(),',
      ],
      [
        '"cost_cents": zod.number().optional(),',
        '"cost_cents": zod.number().nullish(),',
      ],
      [
        '"cost_breakdown": zod.record(zod.string(), zod.unknown()).optional(),',
        '"cost_breakdown": zod.record(zod.string(), zod.unknown()).nullish(),',
      ],
      [
        '"error_message": zod.string().min(1).optional(),',
        '"error_message": zod.string().min(1).nullish(),',
      ],
      [
        '"call_summary": zod.string().optional(),',
        '"call_summary": zod.string().nullish(),',
      ],
      [
        '"ended_reason": zod.string().min(1).optional(),',
        '"ended_reason": zod.string().min(1).nullish(),',
      ],
      [
        '"overall_score": zod.number().optional(),',
        '"overall_score": zod.number().nullish(),',
      ],
      [
        '"response_time_ms": zod.number().optional(),',
        '"response_time_ms": zod.number().nullish(),',
      ],
      [
        '"response_time_seconds": zod.number().optional(),',
        '"response_time_seconds": zod.number().nullish(),',
      ],
      [
        '"assistant_id": zod.string().min(1).optional(),',
        '"assistant_id": zod.string().min(1).nullish(),',
      ],
      [
        '"assistant_phone_number": zod.string().min(1).optional(),',
        '"assistant_phone_number": zod.string().min(1).nullish(),',
      ],
      [
        '"call_type": zod.string().min(1).optional(),',
        '"call_type": zod.string().min(1).nullish(),',
      ],
      [
        '"message_count": zod.number().optional(),',
        '"message_count": zod.number().nullish(),',
      ],
      [
        '"transcript_available": zod.boolean().optional(),',
        '"transcript_available": zod.boolean().nullish(),',
      ],
      [
        "\"transcript\": zod.array(zod.record(zod.string(), jsonValueSchema.describe('Any valid JSON value.'))).optional(),",
        "\"transcript\": zod.array(zod.record(zod.string(), jsonValueSchema.describe('Any valid JSON value.'))).nullish(),",
      ],
      [
        "\"messages\": zod.array(zod.record(zod.string(), jsonValueSchema.describe('Any valid JSON value.'))).optional(),",
        "\"messages\": zod.array(zod.record(zod.string(), jsonValueSchema.describe('Any valid JSON value.'))).nullish(),",
      ],
      [
        '"analysis_data": zod.record(zod.string(), zod.unknown()).optional(),',
        '"analysis_data": zod.record(zod.string(), zod.unknown()).nullish(),',
      ],
      [
        '"evaluation_data": zod.record(zod.string(), zod.unknown()).optional(),',
        '"evaluation_data": zod.record(zod.string(), zod.unknown()).nullish(),',
      ],
      [
        '"call_execution_id": zod.string().min(1).optional(),',
        '"call_execution_id": zod.string().min(1).nullish(),',
      ],
      [
        '"test_execution_id": zod.string().min(1).optional(),',
        '"test_execution_id": zod.string().min(1).nullish(),',
      ],
      [
        '"scenario_id": zod.string().min(1).optional(),',
        '"scenario_id": zod.string().min(1).nullish(),',
      ],
      [
        '"scenario_name": zod.string().min(1).optional(),',
        '"scenario_name": zod.string().min(1).nullish(),',
      ],
      [
        '"scenario_graph_id": zod.string().min(1).optional(),',
        '"scenario_graph_id": zod.string().min(1).nullish(),',
      ],
      ['"turn_count": zod.number(),', '"turn_count": zod.number().nullable(),'],
      ['"talk_ratio": zod.number(),', '"talk_ratio": zod.number().nullable(),'],
      [
        '"agent_talk_percentage": zod.number(),',
        '"agent_talk_percentage": zod.number().nullable(),',
      ],
      [
        '"bot_talk_pct": zod.number(),',
        '"bot_talk_pct": zod.number().nullable(),',
      ],
      [
        '"user_talk_pct": zod.number(),',
        '"user_talk_pct": zod.number().nullable(),',
      ],
      [
        '"avg_agent_latency_ms": zod.number(),',
        '"avg_agent_latency_ms": zod.number().nullable(),',
      ],
      ['"user_wpm": zod.number(),', '"user_wpm": zod.number().nullable(),'],
      ['"bot_wpm": zod.number(),', '"bot_wpm": zod.number().nullable(),'],
      [
        '"user_interruption_count": zod.number(),',
        '"user_interruption_count": zod.number().nullable(),',
      ],
      [
        '"ai_interruption_count": zod.number()',
        '"ai_interruption_count": zod.number().nullable()',
      ],
    ]) {
      zod = assertReplaceInNamedBlock(
        zod,
        "export const TracerTraceVoiceCallDetailResponse = zod.object({",
        anchor,
        replacement,
        `TracerTraceVoiceCallDetailResponse nullable ${anchor}`,
      );
    }
    const columnConfigNullableZodFields = [
      [
        '"group_by": zod.string().min(1).optional(),',
        '"group_by": zod.string().min(1).nullish(),',
      ],
      [
        '"output_type": zod.string().min(1).optional(),',
        '"output_type": zod.string().min(1).nullish(),',
      ],
      [
        '"reverse_output": zod.boolean().optional(),',
        '"reverse_output": zod.boolean().nullish(),',
      ],
      [
        '"annotation_label_type": zod.string().min(1).optional(),',
        '"annotation_label_type": zod.string().min(1).nullish(),',
      ],
      [
        '"choices": zod.array(zod.string().min(1)).optional(),',
        '"choices": zod.array(zod.string().min(1).nullable()).nullish(),',
      ],
      [
        '"eval_template_id": zod.string().min(1).optional(),',
        '"eval_template_id": zod.string().min(1).nullish(),',
      ],
      [
        '"source_field": zod.string().min(1).optional(),',
        '"source_field": zod.string().min(1).nullish(),',
      ],
      [
        '"parent_eval_id": zod.string().min(1).optional()',
        '"parent_eval_id": zod.string().min(1).nullish()',
      ],
    ];
    for (const exportName of listResponseExports) {
      for (const [anchor, replacement] of columnConfigNullableZodFields) {
        zod = assertReplaceInNamedBlock(
          zod,
          `export const ${exportName} = zod.object({`,
          anchor,
          replacement,
          `${exportName} nullable column config`,
        );
      }
      zod = assertReplaceRegexInNamedBlock(
        zod,
        `export const ${exportName} = zod.object({`,
        /("target_type": zod\.enum\(\[[^\]]*\]\))\.optional\(\)/,
        "$1.nullish()",
        `${exportName}.target_type nullable`,
      );
    }

    for (const exportName of listResponseExports.slice(0, -1)) {
      for (const [field, pattern] of [
        [
          "total_rows_exact",
          /("total_rows_exact": zod\.number\(\)(?:\.min\([^)]*\))?)\.optional\(\),/,
        ],
        [
          "next_cursor",
          /("next_cursor": zod\.string\(\)\.min\(1\))\.optional\(\),/,
        ],
        [
          "next_cursor_fingerprint",
          /("next_cursor_fingerprint": zod\.string\(\)\.min\(1\)\.regex\([\s\S]*?\))\.optional\(\),/,
        ],
        [
          "query_error_code",
          /("query_error_code": zod\.string\(\)\.min\(1\))\.optional\(\),/,
        ],
      ]) {
        zod = assertReplaceRegexInNamedBlock(
          zod,
          `export const ${exportName} = zod.object({`,
          pattern,
          "$1.nullish(),",
          `${exportName}.${field} nullable`,
        );
      }
    }

    for (const field of ["next", "previous"]) {
      zod = assertReplaceInNamedBlock(
        zod,
        "export const TracerTraceListVoiceCallsResponse = zod.object({",
        `"${field}": zod.number().min(1),`,
        `"${field}": zod.number().min(1).nullable(),`,
        `TracerTraceListVoiceCallsResponse.${field} nullable`,
      );
    }
    zod = assertReplaceInNamedBlock(
      zod,
      "export const TracerTraceListVoiceCallsResponse = zod.object({",
      '"next_cursor": zod.string().min(1).optional(),',
      '"next_cursor": zod.string().min(1).nullish(),',
      "TracerTraceListVoiceCallsResponse.next_cursor nullable",
    );
    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const TracerTraceListVoiceCallsResponse = zod.object({",
      /("next_cursor_fingerprint": zod\.string\(\)\.min\(1\)\.regex\([\s\S]*?\))\.optional\(\),/,
      "$1.nullish(),",
      "TracerTraceListVoiceCallsResponse.next_cursor_fingerprint nullable",
    );
    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const ModelHubAnnotationQueuesItemsAddItemsResponse = zod.object({",
      /("next_cursor": zod\.string\(\)\.min\(1\))\.optional\(\)(,?)/,
      "$1.nullish()$2",
      "ModelHubAnnotationQueuesItemsAddItemsResponse.next_cursor nullable",
    );
    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const ModelHubAnnotationQueuesItemsAddItemsResponse = zod.object({",
      /("next_cursor_fingerprint": zod\.string\(\)\.min\(1\)\.regex\([\s\S]*?\))\.optional\(\)(,?)/,
      "$1.nullish()$2",
      "ModelHubAnnotationQueuesItemsAddItemsResponse.next_cursor_fingerprint nullable",
    );

    for (const field of [
      "session_id",
      "session_name",
      "project_id",
      "start_time",
      "end_time",
      "created_at",
      "duration",
      "total_cost",
      "total_tokens",
      "total_traces_count",
      "user_id",
      "user_id_type",
      "user_id_hash",
    ]) {
      zod = assertReplaceRegexInNamedBlock(
        zod,
        "export const TracerTraceSessionListSessionsResponse = zod.object({",
        new RegExp(`("${field}": zod\\.[^\\n]+)\\.optional\\(\\)(,?)`),
        "$1.nullish()$2",
        `TracerTraceSessionListSessionsResponse.${field} nullable`,
      );
    }
    for (const field of ["first_message", "last_message"]) {
      zod = assertReplaceRegexInNamedBlock(
        zod,
        "export const TracerTraceSessionListSessionsResponse = zod.object({",
        new RegExp(
          `("${field}": jsonValueSchema)\\.optional\\(\\)(\\.describe\\('Any valid JSON value\\.'\\))(,?)`,
        ),
        "$1.nullish()$2$3",
        `TracerTraceSessionListSessionsResponse.${field} nullable`,
      );
    }
    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const TracerTraceSessionListSessionsResponse = zod.object({",
      /("table": zod\.array\(\s*zod\.object\(\{[\s\S]*?"user_id_hash": zod\.string\(\)\.nullish\(\),?\s*)\}\)(\s*\),)/,
      "$1}).catchall(jsonValueSchema)$2",
      "TracerTraceSessionListSessionsResponse dynamic JSON row values",
    );

    for (const field of [
      "trace_id",
      "project_id",
      "trace_name",
      "start_time",
      "created_at",
      "latency",
      "status",
      "node_type",
      "model",
      "provider",
      "user_id",
      "session_id",
      "cost",
      "total_tokens",
      "prompt_tokens",
      "completion_tokens",
    ]) {
      zod = assertReplaceRegexInNamedBlock(
        zod,
        "export const TracerTraceListTracesOfSessionResponse = zod.object({",
        new RegExp(`("${field}": zod\\.[^\\n]+)\\.optional\\(\\)(,?)`),
        "$1.nullish()$2",
        `TracerTraceListTracesOfSessionResponse.${field} nullable`,
      );
    }
    for (const field of ["tags", "input", "output"]) {
      zod = assertReplaceRegexInNamedBlock(
        zod,
        "export const TracerTraceListTracesOfSessionResponse = zod.object({",
        new RegExp(
          `("${field}": jsonValueSchema)\\.optional\\(\\)(\\.describe\\('Any valid JSON value\\.'\\))(,?)`,
        ),
        "$1.nullish()$2$3",
        `TracerTraceListTracesOfSessionResponse.${field} nullable`,
      );
    }
    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const TracerTraceListTracesOfSessionResponse = zod.object({",
      /("table": zod\.array\(\s*zod\.object\(\{[\s\S]*?"output": jsonValueSchema\.nullish\(\)\.describe\('Any valid JSON value\.'\),?\s*)\}\)(\.describe\()/,
      "$1}).catchall(jsonValueSchema)$2",
      "TracerTraceListTracesOfSessionResponse dynamic JSON row values",
    );

    for (const field of [
      "id",
      "trace_id",
      "project_id",
      "call_id",
      "phone_number",
      "customer_name",
      "status",
      "call_type",
      "ended_reason",
      "call_summary",
      "started_at",
      "created_at",
      "ended_at",
      "duration_seconds",
      "cost_cents",
    ]) {
      zod = assertReplaceRegexInNamedBlock(
        zod,
        "export const TracerTraceListVoiceCallsResponse = zod.object({",
        new RegExp(`("${field}": zod\\.[^\\n]+)\\.optional\\(\\)(,?)`),
        "$1.nullish()$2",
        `TracerTraceListVoiceCallsResponse.${field} nullable`,
      );
    }
    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const TracerTraceListVoiceCallsResponse = zod.object({",
      /("results": zod\.array\(\s*zod\.object\(\{[\s\S]*?"cost_cents": zod\.number\(\)\.nullish\(\),?\s*)\}\)(\s*\),)/,
      "$1}).catchall(jsonValueSchema)$2",
      "TracerTraceListVoiceCallsResponse dynamic JSON row values",
    );

    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const TracerDashboardFilterValuesResponse = zod.object({",
      /("next_cursor": zod\.string\(\)\.min\(1\)(?:\.max\([^)]*\))?)\.optional\(\),/,
      "$1.nullish(),",
      "TracerDashboardFilterValuesResponse.next_cursor nullable",
    );
    for (const [field, pattern] of [
      ["total", /("total": zod\.number\(\)(?:\.min\([^)]*\))?)\.optional\(\),/],
      [
        "next_cursor",
        /("next_cursor": zod\.string\(\)\.min\(1\)(?:\.max\([^)]*\))?)\.optional\(\),/,
      ],
    ]) {
      zod = assertReplaceRegexInNamedBlock(
        zod,
        "export const TracerDashboardMetricsResponse = zod.object({",
        pattern,
        "$1.nullish(),",
        `TracerDashboardMetricsResponse.${field} nullable`,
      );
    }

    for (const fieldPrefix of ["Nodes", "Edges", "PathEdges"]) {
      zod = assertReplaceInNamedBlock(
        zod,
        "export const TracerTraceAgentGraphResponse = zod.object({",
        `"trace_count": zod.number().min(tracerTraceAgentGraphResponseResult${fieldPrefix}ItemTraceCountMin),`,
        `"trace_count": zod.number().min(tracerTraceAgentGraphResponseResult${fieldPrefix}ItemTraceCountMin).nullable(),`,
        `TracerTraceAgentGraphResponse.${fieldPrefix}.trace_count nullable`,
      );
    }

    zod = assertReplaceInNamedBlock(
      zod,
      "export const AgentccApiKeysBulkListResponse = zod.object({",
      '"expires_at": zod.iso.datetime({"offset":true})',
      '"expires_at": zod.iso.datetime({"offset":true}).nullable()',
      "AgentccApiKeysBulkListResponse.expires_at nullable",
    );

    // x-string-or-array: orval generates zod.looseObject({}) for these
    // fields. Use the unique description emitted by StringOrArrayField as anchor.
    zod = assertReplace(
      zod,
      `zod.looseObject({\n\n}).describe('Plain text string or array of content-part objects.')`,
      `zod.union([zod.string(), zod.array(zod.unknown())]).describe('Plain text string or array of content-part objects.')`,
      "x-string-or-array zod (required) → union(string, array)",
    );

    // x-string-or-object: orval generates zod.looseObject({}) for these
    // fields too. Use the unique description emitted by StringOrObjectField as anchor.
    zod = assertReplace(
      zod,
      `zod.looseObject({\n\n}).optional().describe('String or JSON object.')`,
      `zod.union([zod.string(), zod.looseObject({})]).optional().describe('String or JSON object.')`,
      "x-string-or-object zod (optional) → union(string, object)",
    );
    zod = assertReplace(
      zod,
      `zod.looseObject({\n\n}).nullish().describe('String or JSON object.')`,
      `zod.union([zod.string(), zod.looseObject({})]).nullish().describe('String or JSON object.')`,
      "x-string-or-object zod (nullable) → nullable union(string, object)",
    );
    // Default variant: fields declared with a default (e.g.
    // PromptTemplateData.response_format's default="text") emit
    // `.default(<generated constant>)` between .passthrough() and .describe().
    // Generic over the constant name so any future string-or-object field
    // with a default is rewritten too, and fail-loud so the union can't
    // silently regress to object-only for exactly these sites again.
    zod = assertReplaceRegex(
      zod,
      /zod\.looseObject\(\{\n\n\}\)\.default\((\w+)\)\.describe\('String or JSON object\.'\)/g,
      "zod.union([zod.string(), zod.looseObject({})]).default($1).describe('String or JSON object.')",
      "x-string-or-object zod (default) → union(string, object)",
    );
    // Required variant: kept for forward-compat. No StringOrObjectField is
    // currently declared without `required=False`, so this is intentionally
    // soft — silent no-op is fine because the optional variant above is the
    // one that locks today's behavior.
    zod = zod.replaceAll(
      `zod.looseObject({\n\n}).describe('String or JSON object.')`,
      `zod.union([zod.string(), zod.looseObject({})]).describe('String or JSON object.')`,
    );

    // additionalProperties:true on PromptModelParams / PromptConfiguration:
    // orval does not add .passthrough() for inline object schemas. Anchor on
    // the }).default(CONSTANT) suffix orval emits for each serializer. Split
    // per-target so a missing anchor for one field fails the build instead of
    // hiding behind a sibling that still matches.
    for (const target of ["ModelParams", "Configuration"]) {
      zod = assertReplaceRegex(
        zod,
        new RegExp(
          `\\}\\)\\.default\\((modelHubExperimentsV2(?:Create|Update)Body[A-Za-z]+${target}[A-Za-z]*Default)\\),`,
          "g",
        ),
        "}).passthrough().default($1),",
        `${target} → .passthrough() escape hatch`,
      );
    }

    // MessageItem: additionalProperties:true on the swagger, but messages has
    // no orval "*Default" constant to anchor on (it's .optional(), not .default()).
    // Anchor on the unique closing field pair "tool_call_id" + "id" instead —
    // no other object in the generated file shares that pair, and this fails
    // loudly if MessageItemSerializer's field list changes.
    zod = assertReplace(
      zod,
      `"tool_call_id": zod.string().min(1).optional(),\n  "id": zod.string().min(1).optional()\n})).optional(),`,
      `"tool_call_id": zod.string().min(1).optional(),\n  "id": zod.string().min(1).optional()\n}).passthrough()).optional(),`,
      "MessageItem → .passthrough() (additionalProperties: true)",
    );

    // PromptConfig already declares these fields x-nullable in Swagger; Orval
    // drops that extension and incorrectly rejects the serializer's null defaults.
    zod = makeObjectPropertiesNullable(
      zod,
      [
        "ModelHubDevelopsAddRunPromptColumnCreateBody",
        "ModelHubDevelopsEditRunPromptColumnCreateBody",
        "ModelHubDevelopsPreviewRunPromptColumnCreateBody",
      ],
      "config",
      promptConfigNullableFields,
    );
    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const ModelHubTestEvaluationCreateBody =",
      /("variable_keys": )zod\.looseObject\(\{\s*\}\)/,
      "$1jsonValueSchema",
      "TestEvalTemplate.variable_keys JSON value",
    );
    zod = preserveDefaultLiterals(zod);

    // Read aliases share the existing GET validator, including its JSON/nullable fixes.
    const responseName = (id) =>
      id
        .split(/[-_]/)
        .map((part) => part[0].toUpperCase() + part.slice(1))
        .join("") + "Response";
    for (const operation of Object.values(swagger.paths)) {
      if (!operation.post?.["x-read-query-post"]) continue;
      if (
        JSON.stringify(operation.get.responses) !==
        JSON.stringify(operation.post.responses)
      ) {
        throw new Error("Read POST and GET response contracts differ.");
      }
      const getName = responseName(operation.get.operationId);
      const postName = responseName(operation.post.operationId);
      if (!zod.includes(`export const ${getName} =`))
        throw new Error(`Missing read response ${getName}`);
      zod = assertReplaceRegexInNamedBlock(
        zod,
        `export const ${postName} =`,
        / =[\s\S]*/,
        ` = ${getName};\n\n`,
        postName,
      );
    }
    for (const response of [
      "TracerEvalTaskListResponse",
      "TracerEvalTaskReadResponse",
      "TracerEvalTaskUpdateResponse",
      "TracerEvalTaskPartialUpdateResponse",
      "TracerEvalTaskGetEvalDetailsResponse",
      "TracerEvalTaskGetEvalTaskLogsResponse",
      "TracerEvalTaskListEvalTasksResponse",
      "TracerEvalTaskListEvalTasksWithProjectNameResponse",
    ]) {
      zod = assertReplaceInNamedBlock(
        zod,
        `export const ${response} =`,
        '"failure_reason": zod.string().min(1).optional()',
        '"failure_reason": zod.string().min(1).nullish()',
        `${response}.failure_reason nullable`,
      );
    }
    for (const pattern of [
      /("(?:start_time|end_time)": zod\.iso\.datetime\(\{[^}]*\}\))/g,
      /("(?:status|run_type)": zod\.string\(\))/g,
    ]) {
      zod = assertReplaceRegexInNamedBlock(
        zod,
        "export const TracerEvalTaskGetEvalTaskLogsResponse =",
        pattern,
        "$1.nullable()",
        "nullable task Logs fields",
      );
    }
    const taskDetailsDeclaration =
      "export const TracerEvalTaskGetEvalDetailsResponse = zod.object({";
    zod = assertReplaceInNamedBlock(
      zod,
      taskDetailsDeclaration,
      '"end": zod.string().min(1).optional()',
      '"end": zod.string().min(1).nullish()',
      "task details live sampling window end nullable",
    );
    zod = assertReplaceRegexInNamedBlock(
      zod,
      taskDetailsDeclaration,
      /zod\.looseObject\(\{\n\n\}\)(?=(?:\.(?:optional|nullish|nullable)\(\)|\.default\([^)]*\))*\.describe\('Any valid JSON value\.'\))/g,
      "jsonValueSchema",
      "task details mapping/config recursive JSON values",
    );
    for (const field of [
      "name",
      "project_name",
      "template_id",
      "templateId",
      "model",
      "evalType",
      "templateType",
      "outputType",
      "last_run",
      "spans_limit",
      "sampling_rate",
      "weekly_spend_limit_usd",
    ]) {
      zod = assertReplaceRegexInNamedBlock(
        zod,
        taskDetailsDeclaration,
        new RegExp(
          `("${field}": zod\\.(?:(?:string|number|uuid)\\(\\)|iso\\.datetime\\([^)]*\\)))(?=,|\\n)`,
          "g",
        ),
        "$1.nullable()",
        `task details ${field} nullable`,
      );
    }
    for (const field of ["status", "run_type"]) {
      zod = assertReplaceRegexInNamedBlock(
        zod,
        taskDetailsDeclaration,
        new RegExp(`("${field}": zod\\.enum\\(\\[[^\\]]+\\]\\))(?=,|\\n)`, "g"),
        "$1.nullable()",
        `task details ${field} nullable`,
      );
    }
    // These two nested objects end immediately before the next required field.
    for (const next of ["created_at", "last_run"]) {
      zod = assertReplaceRegexInNamedBlock(
        zod,
        taskDetailsDeclaration,
        new RegExp(`(\\}\\))(?=,\\n  "${next}")`),
        "$1.nullable()",
        `task details nullable object before ${next}`,
      );
    }

    // The same organization API key expiry fields, in the zod schemas.
    for (const name of [
      "AccountsKeyGenerateSecretKeyBody",
      "AccountsKeyGenerateSecretKeyResponse",
      "AccountsKeyGetSecretKeysResponse",
    ]) {
      zod = assertReplaceRegexInNamedBlock(
        zod,
        `export const ${name} =`,
        /("expires_at": zod\.iso\.datetime\(\{[^}]*\}\))/g,
        "$1.nullable()",
        `${name}.expires_at nullable`,
      );
    }
    // PostgreSQL UUID columns accept any 32-hex UUID (including deterministic
    // seed/fixture UUIDs whose version/variant nibbles are outside RFC 4122
    // v1-v8). Zod v4's `zod.guid()` preserves Zod v3's `zod.string().uuid()`
    // semantics while still rejecting malformed non-UUID strings.
    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const SimulateApiAgentFixRunsSubmitAttemptBody =",
      /("?tree"?:\s*zod\.instanceof\()File(\))/,
      "$1Blob$2",
      "SimulateApiAgentFixRunsSubmitAttemptBody.tree accepts Blob",
    );
    zod = zod.replace(/\bzod\.uuid\(\)/g, "zod.guid()");
    fs.writeFileSync(zodOutputPath, zod);
  }
  await formatGeneratedFiles(outputDir);
  normalizeGeneratedFileEndings(outputDir);
}

async function main() {
  const swagger = JSON.parse(fs.readFileSync(swaggerPath, "utf8"));
  const managementApiSwagger = buildManagementApiSwagger(swagger);
  const tempDir = fs.mkdtempSync(path.join(os.tmpdir(), "futureagi-openapi-"));
  const tempSchemaPath = path.join(tempDir, "management-openapi.json");
  fs.writeFileSync(
    tempSchemaPath,
    JSON.stringify(managementApiSwagger, null, 2),
  );

  try {
    if (process.argv.includes("--check")) {
      const changed = await checkGeneratedOutput({
        outputDir,
        mutatorPath,
        generate: (directory, mutator) =>
          runGeneration(tempSchemaPath, swagger, directory, mutator),
      });
      if (changed.length) {
        console.error(
          [
            "Generated OpenAPI clients are out of date. Run `yarn contracts:generate`.",
            ...changed.map(
              (name) =>
                `  - ${path.relative(frontendRoot, path.join(outputDir, name))}`,
            ),
          ].join("\n"),
        );
        process.exitCode = 1;
      }
    } else {
      const before = snapshotGeneratedFiles();
      try {
        await runGeneration(tempSchemaPath, swagger, outputDir, mutatorPath);
      } catch (error) {
        restoreSnapshot(before);
        throw error;
      }
    }
  } finally {
    fs.rmSync(tempDir, { recursive: true, force: true });
  }
}

if (
  process.argv[1] &&
  path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)
) {
  await main();
}
