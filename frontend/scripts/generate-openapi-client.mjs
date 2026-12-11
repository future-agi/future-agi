/* eslint-env node */
/* eslint-disable no-console */
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { generate } from "orval";
import prettier from "prettier";
import ts from "typescript";

import { buildManagementApiSwagger } from "./openapi-client-schema.mjs";
import { normalizeExperimentEntrySchema } from "./experiment-entry-contract.mjs";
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
  // Swagger converters need not rewrite refs inside vendor union branches.
  if (typeof result.$ref === "string") {
    result.$ref = result.$ref.replace(
      /^#\/definitions\//,
      "#/components/schemas/",
    );
  }
  const nullable = result["x-nullable"] === true;
  delete result["x-nullable"];
  if (result["x-oneOf"]) {
    result = { description: result.description, oneOf: result["x-oneOf"] };
  } else if (result["x-anyOf"]) {
    result = { description: result.description, anyOf: result["x-anyOf"] };
  }
  if (!nullable) return result;
  // The default belongs to the nullable union, not its non-null branch.
  // Otherwise Orval emits zod.string().default(null) inside that branch.
  const { default: defaultValue, ...value } = result;
  return {
    anyOf: [value, { type: "null" }],
    ...(Object.hasOwn(result, "default") ? { default: defaultValue } : {}),
  };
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
  if (result.properties || result.$ref || result.oneOf || result.anyOf) {
    const annotations = {};
    for (const key of ["default", "description", "readOnly"]) {
      if (Object.hasOwn(result, key)) {
        annotations[key] = result[key];
        delete result[key];
      }
    }
    return { ...annotations, anyOf: [result, { type: "null" }] };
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
  AgentFixDisposition: [],
  AgentFixCandidate: ["verdict"],
  AgentFixCandidateDetail: ["verdict"],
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
// Existing definitions where only the listed fields should become nullable,
// keeping the rest of each definition's schema unchanged.
const NULLABLE_FIELDS_ONLY = {
  RunExecution: ["cost"],
  HarnessJobRead: ["cost"],
  HarnessRunCreate: ["max_credits"],
  HarnessRunCreateResponse: ["max_credits"],
  ExecuteRunTest: ["max_credits"],
  RunTestExecutionResponse: ["max_credits"],
  CallExecutionRerun: ["max_credits"],
  // A binding may have no name, and reports no average when nothing is graded.
  EvalBindingSummary: ["name", "avg_score"],
  // A template reports no total when none of its bindings has anything graded.
  EvalTemplateSummary: ["total_pass_rate", "total_avg", "total_choices_avg"],
};
const NULLABLE_REFS = {
  // A checking or paused adaptation has no final proof, failure, or composition yet.
  HarnessAdaptationDesign: [],
  ...AGENT_FIX_ISSUE_NULLABLE_REFS,
  ...EVIDENCE_IMPORT_NULLABLE_REFS,
  ...HARNESS_LOCKED_VERSION_NULLABLE_REFS,
  ...HARNESS_READINESS_NULLABLE_REFS,
  ...ASK_LISTING_NULLABLE_REFS,
  ...RUN_BUDGET_NULLABLE_REFS,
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
};

function hasNullableFields(name) {
  return (
    name.startsWith("SimulationEvidence") ||
    name.startsWith("AgentFixIssue") ||
    name in NULLABLE_REFS ||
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
          // This upgrader also rewrites refs inside vendor unions.
          name === "PromptConfigEntry" || name.startsWith("BestOf")
            ? normalizeExperimentEntrySchema(schema)
            : name.startsWith("HostUpdateStatusResponse") ||
                // Every non-ready source state sends kind and the ids as explicit null.
                name === "EvalLogSourceNavigation" ||
                // A log row sends explicit null for ids its source does not have.
                name === "EvalApiLogRowResponseResult" ||
                // These dataset contracts declare nullable defaults and evidence.
                name.startsWith("Assignment") ||
                name.startsWith("Classification") ||
                name.startsWith("Board") ||
                // A registry entry sends explicit null for an unset review,
                // probe or upstream time.
                name === "MCPRegistryEntry" ||
                name === "MCPRegistryListResponse" ||
                // A run with no envelope limit sends max_calls as explicit null.
                name === "MCPRunGuardState" ||
                // A project with no runs in the window sends error_rate,
                // latency_ms, cost and last_run_at as explicit null.
                name.startsWith("TracerRunSummary") ||
                // Preserve the three disjoint snapshot/row-change modes.
                name === "DatasetVersionCreate"
              ? normalizeHostStatusSchema(schema)
              : schema,
        ]),
      ),
    },
  };
}

// BEGIN structural contract repairs
// Resolve generated syntax, not Orval's branch suffixes or closing-brace layout.
// Every expected export, branch, field, requiredness and bound is asserted.
function contractAssert(condition, label) {
  if (!condition) {
    throw new Error(`Contract post-processing failed: ${label}`);
  }
}

function contractAst(source) {
  const file = ts.createSourceFile(
    "generated.ts",
    source,
    ts.ScriptTarget.Latest,
    true,
  );
  contractAssert(
    file.parseDiagnostics.length === 0,
    "invalid generated syntax",
  );
  const values = new Map();
  const types = new Map();
  const edits = new Map();
  for (const statement of file.statements) {
    if (ts.isVariableStatement(statement)) {
      for (const declaration of statement.declarationList.declarations) {
        if (ts.isIdentifier(declaration.name)) {
          values.set(declaration.name.text, declaration.initializer);
        }
      }
    } else if (
      ts.isTypeAliasDeclaration(statement) ||
      ts.isInterfaceDeclaration(statement)
    ) {
      types.set(statement.name.text, statement);
    }
  }
  function resolve(node, kind, seen = new Set()) {
    contractAssert(node, `missing generated ${kind}`);
    if (
      ts.isParenthesizedExpression(node) ||
      ts.isAsExpression(node) ||
      ts.isParenthesizedTypeNode(node)
    ) {
      return resolve(node.expression || node.type, kind, seen);
    }
    const name =
      kind === "value" && ts.isIdentifier(node)
        ? node.text
        : kind === "type" && ts.isTypeReferenceNode(node)
          ? node.typeName.getText(file)
          : null;
    if (name) {
      contractAssert(!seen.has(name), `cyclic generated ${kind}: ${name}`);
      seen.add(name);
      return resolve((kind === "value" ? values : types).get(name), kind, seen);
    }
    return ts.isTypeAliasDeclaration(node)
      ? resolve(node.type, kind, seen)
      : node;
  }
  function edit(start, end, text) {
    const key = `${start}:${end}`;
    contractAssert(
      !edits.has(key) || edits.get(key).text === text,
      "conflicting edits",
    );
    edits.set(key, { start, end, text });
  }
  return {
    file,
    values,
    types,
    value: (node) => resolve(node, "value"),
    type: (node) => resolve(node, "type"),
    replace: (node, text) => edit(node.getStart(file), node.end, text),
    append: (node, text) => edit(node.end, node.end, text),
    finish() {
      let boundary = source.length;
      for (const { start, end, text } of [...edits.values()].sort(
        (a, b) => b.start - a.start,
      )) {
        contractAssert(end <= boundary, "overlapping generated edits");
        source = source.slice(0, start) + text + source.slice(end);
        boundary = start;
      }
      return source;
    },
  };
}

const snapshotBranchFields = [
  ["items", "parent_version_id", "description", "metadata", "source_revision"],
  ["base_version_id", "description", "tag", "operations"],
  ["base_version_id", "description", "tag", "restore_from"],
];

function contractFields(members, expected, label) {
  const fields = new Map(members.map((member) => [member.name?.text, member]));
  contractAssert(
    fields.size === members.length &&
      fields.size === expected.length &&
      expected.every((name) => fields.has(name)),
    `${label} fields`,
  );
  return fields;
}

function repairDatasetSnapshotZod(source, operationSchema) {
  const prefix = "export const DatasetVersionsCreateBody =";
  contractAssert(source.includes(prefix), "snapshot export declaration");
  const ast = contractAst(source);
  function call(node, method) {
    node = ast.value(node);
    while (
      ts.isCallExpression(node) &&
      ts.isPropertyAccessExpression(node.expression)
    ) {
      if (node.expression.name.text === method) return node;
      const receiver = node.expression.expression;
      if (ts.isIdentifier(receiver) && receiver.text === "zod") break;
      node = ast.value(receiver);
    }
    return undefined;
  }
  function presence(node, optional, label) {
    contractAssert(!call(node, "default"), `${label} unexpected default`);
    contractAssert(
      Boolean(call(node, "optional") || call(node, "nullish")) === optional,
      `${label} requiredness`,
    );
  }
  function nonNullable(node, label) {
    contractAssert(
      !call(node, "nullable") && !call(node, "nullish"),
      `${label} non-null`,
    );
  }
  function nonNull(node) {
    const nullable = call(node, "nullable") || call(node, "nullish");
    if (nullable) return nullable.expression.expression;
    const union = call(node, "union");
    if (!union) return node;
    const variants = union.arguments[0];
    contractAssert(
      ts.isArrayLiteralExpression(variants),
      "nullable union variants",
    );
    const nonNulls = variants.elements.filter((entry) => !call(entry, "null"));
    contractAssert(
      variants.elements.length === 2 && nonNulls.length === 1,
      "nullable union shape",
    );
    return nonNulls[0];
  }
  function bound(node, method, expected, label) {
    const limit = call(node, method)?.arguments[0];
    const value = limit && ast.value(limit);
    contractAssert(
      value && ts.isNumericLiteral(value) && Number(value.text) === expected,
      `${label} ${method} ${expected}`,
    );
  }
  function string(node, optional, label, { uuid = false, max } = {}) {
    presence(node, optional, label);
    const value = nonNull(node);
    contractAssert(call(value, "string"), `${label} string`);
    if (uuid) contractAssert(call(value, "uuid"), `${label} UUID`);
    if (max !== undefined) bound(value, "max", max, label);
  }
  function json(node, label) {
    const value = nonNull(node);
    const object = call(value, "object")?.arguments[0];
    contractAssert(
      call(value, "unknown") ||
        (object &&
          ts.isObjectLiteralExpression(object) &&
          object.properties.length === 0),
      `${label} JSON placeholder`,
    );
  }
  function jsonProperty(member, optional, excludeNull = false) {
    const node = member.initializer;
    presence(node, optional, member.name.text);
    json(node, member.name.text);
    const description = call(node, "describe");
    ast.replace(
      node,
      "jsonValueSchema" +
        (excludeNull ? ".refine((value) => value !== null)" : "") +
        (optional ? ".optional()" : "") +
        (description
          ? `.describe(${description.arguments[0].getText(ast.file)})`
          : ""),
    );
  }
  function record(node, label) {
    nonNullable(node, label);
    const args = call(node, "record")?.arguments;
    contractAssert(
      args && args.length >= 1 && args.length <= 2,
      `${label} record`,
    );
    if (args.length === 2) {
      contractAssert(call(args[0], "string"), `${label} keys`);
    }
    json(args[args.length - 1], label);
    ast.replace(args[args.length - 1], "jsonValueSchema");
  }
  function object(node, expected, label, optional = false) {
    presence(node, optional, label);
    nonNullable(node, label);
    const shape = call(node, "object");
    contractAssert(
      shape && ts.isObjectLiteralExpression(shape.arguments[0]),
      `${label} object`,
    );
    contractAssert(
      !call(node, "passthrough") &&
        !call(node, "catchall") &&
        !call(node, "strip"),
      `${label} closed object`,
    );
    const fields = contractFields(
      shape.arguments[0].properties,
      expected,
      label,
    );
    contractAssert(
      [...fields.values()].every(ts.isPropertyAssignment),
      `${label} properties`,
    );
    ast.append(shape, ".strict()");
    return fields;
  }
  // Walk the shared operation definition, not an untyped dictionary. Assert
  // every generated member before repairing only JSON/nullability/strictness.
  function operation(node, schema, optional = false, label = "operation") {
    contractAssert(schema && typeof schema === "object", `${label} schema`);
    const defaultCall = call(node, "default");
    if (Object.hasOwn(schema, "default")) {
      const actual = defaultCall && ast.value(defaultCall.arguments[0]);
      contractAssert(
        optional &&
          actual?.kind === ts.SyntaxKind.TrueKeyword &&
          schema.default === true,
        `${label} default`,
      );
    } else {
      presence(node, optional, label);
    }
    if (schema["x-json-value"]) {
      json(node, label);
      const description = call(node, "describe");
      ast.replace(
        node,
        "jsonValueSchema" +
          (optional ? ".optional()" : "") +
          (description
            ? `.describe(${description.arguments[0].getText(ast.file)})`
            : ""),
      );
      return;
    }
    const value = nonNull(node);
    if (!schema["x-nullable"]) nonNullable(node, label);
    if (schema.enum) {
      const literals =
        schema.enum.length === 1
          ? [call(value, "literal")?.arguments[0]]
          : call(value, "enum")?.arguments[0];
      const entries = Array.isArray(literals)
        ? literals
        : literals && ast.value(literals).elements;
      contractAssert(
        entries &&
          entries.length === schema.enum.length &&
          entries.every(
            (entry, index) =>
              entry &&
              (ts.isStringLiteral(entry)
                ? entry.text === schema.enum[index]
                : entry.kind === ts.SyntaxKind.TrueKeyword &&
                  schema.enum[index] === true),
          ),
        `${label} enum`,
      );
    } else if (schema.type === "string") {
      contractAssert(call(value, "string"), `${label} string`);
      if (schema.format === "uuid") {
        contractAssert(call(value, "uuid"), `${label} UUID`);
      }
      if (schema.minLength !== undefined) {
        bound(value, "min", schema.minLength, label);
      }
      if (schema.maxLength !== undefined) {
        bound(value, "max", schema.maxLength, label);
      }
    } else if (schema.type === "array") {
      const element = call(value, "array")?.arguments[0];
      contractAssert(element, `${label} array`);
      operation(element, schema.items, false, `${label} item`);
    } else if (schema.type === "object" && schema.properties) {
      contractAssert(
        schema.additionalProperties === false,
        `${label} closed schema`,
      );
      const fields = object(
        value,
        Object.keys(schema.properties),
        label,
        optional,
      );
      for (const [name, property] of Object.entries(schema.properties)) {
        operation(
          fields.get(name).initializer,
          property,
          !schema.required?.includes(name),
          `${label}.${name}`,
        );
      }
    } else if (schema.type === "object" && schema.additionalProperties) {
      record(value, label);
    } else {
      contractAssert(schema.type === "object", `${label} supported type`);
      json(value, label);
      // Unshaped selection filters/search still contain JSON object values.
      const description = call(node, "describe");
      contractAssert(call(value, "object"), `${label} object placeholder`);
      ast.replace(
        node,
        "zod.record(zod.string(), jsonValueSchema)" +
          (optional ? ".optional()" : "") +
          (description
            ? `.describe(${description.arguments[0].getText(ast.file)})`
            : ""),
      );
    }
    if (
      schema["x-nullable"] &&
      !call(node, "nullable") &&
      !call(node, "nullish")
    ) {
      ast.append(node, ".nullable()");
    }
  }
  const root = ast.values.get("DatasetVersionsCreateBody");
  presence(root, false, "snapshot union");
  nonNullable(root, "snapshot union");
  const variants = call(root, "union")?.arguments[0];
  contractAssert(
    variants &&
      ts.isArrayLiteralExpression(variants) &&
      variants.elements.length === 3,
    "snapshot three-way union",
  );
  for (const [index, branch] of variants.elements.entries()) {
    presence(branch, false, `snapshot branch ${index}`);
    const fields = object(
      branch,
      snapshotBranchFields[index],
      `snapshot branch ${index}`,
    );
    const value = (name) => fields.get(name).initializer;
    string(value("description"), true, "description");
    if (index === 0) {
      string(value("source_revision"), true, "source_revision", { max: 255 });
      string(value("parent_version_id"), true, "parent_version_id", {
        uuid: true,
      });
      ast.append(value("parent_version_id"), ".nullable()");
      presence(value("metadata"), true, "snapshot metadata");
      record(value("metadata"), "snapshot metadata");
      presence(value("items"), false, "snapshot items");
      nonNullable(value("items"), "snapshot items");
      bound(value("items"), "max", 10000, "snapshot items");
      const item = call(value("items"), "array")?.arguments[0];
      const provenance = [
        "example_id",
        "external_id",
        "source_trace_id",
        "source_span_id",
        "legacy_row_id",
      ];
      const itemFields = object(
        item,
        ["input", "expected", "metadata", ...provenance],
        "snapshot item",
      );
      jsonProperty(itemFields.get("input"), false, true);
      jsonProperty(itemFields.get("expected"), true);
      presence(itemFields.get("metadata").initializer, true, "item metadata");
      record(itemFields.get("metadata").initializer, "item metadata");
      for (const name of provenance) {
        const node = itemFields.get(name).initializer;
        string(node, true, name, {
          uuid: name === "example_id" || name === "legacy_row_id",
          max:
            name === "external_id"
              ? 500
              : name.startsWith("source_")
                ? 255
                : undefined,
        });
        ast.append(node, ".nullable()");
      }
    } else {
      string(value("base_version_id"), false, "base_version_id", {
        uuid: true,
      });
      ast.append(value("base_version_id"), ".nullable()");
      string(value("tag"), true, "tag");
      if (index === 1) {
        presence(value("operations"), false, "operations");
        nonNullable(value("operations"), "operations");
        bound(value("operations"), "max", 10000, "operations");
        const item = call(value("operations"), "array")?.arguments[0];
        operation(item, operationSchema);
      } else {
        jsonProperty(fields.get("restore_from"), false, true);
      }
    }
  }
  return ast.finish();
}

function repairDatasetSnapshotTypes(source, operationSchema) {
  const ast = contractAst(source);
  const union = ast.type(ast.types.get("DatasetVersionCreateApi"));
  contractAssert(
    ts.isUnionTypeNode(union) && union.types.length === 3,
    "snapshot type union",
  );
  function field(fields, name, optional) {
    const member = fields.get(name);
    contractAssert(
      ts.isPropertySignature(member) &&
        Boolean(member.questionToken) === optional,
      `${name} type requiredness`,
    );
    return member.type;
  }
  function isNull(node) {
    return (
      ts.isLiteralTypeNode(node) &&
      node.literal.kind === ts.SyntaxKind.NullKeyword
    );
  }
  function string(node, allowNull = false) {
    const value = ast.type(node);
    contractAssert(
      value.kind === ts.SyntaxKind.StringKeyword ||
        (allowNull &&
          ts.isUnionTypeNode(value) &&
          value.types.length === 2 &&
          value.types.some(isNull) &&
          value.types.some(
            (type) => type.kind === ts.SyntaxKind.StringKeyword,
          )),
      "snapshot string type",
    );
  }
  function nullable(node) {
    string(node, true);
    ast.replace(node, `(${node.getText(ast.file)}) | null`);
  }
  function json(node) {
    const value = ast.type(node);
    if (ts.isUnionTypeNode(value)) {
      contractAssert(
        value.types.length === 2 && value.types.some(isNull),
        "JSON type union",
      );
      json(value.types.find((type) => !isNull(type)));
    } else if (ts.isTypeLiteralNode(value)) {
      const index = value.members[0];
      contractAssert(
        value.members.length === 1 &&
          ts.isIndexSignatureDeclaration(index) &&
          index.parameters[0].type.kind === ts.SyntaxKind.StringKeyword &&
          index.type.kind === ts.SyntaxKind.UnknownKeyword,
        "JSON object placeholder type",
      );
    } else {
      contractAssert(
        value.kind === ts.SyntaxKind.UnknownKeyword,
        "JSON placeholder type",
      );
    }
  }
  function record(node, label) {
    const map = ast.type(node);
    contractAssert(ts.isTypeLiteralNode(map), `${label} map`);
    const indexes = map.members.filter(ts.isIndexSignatureDeclaration);
    contractAssert(
      indexes.length === 1 && map.members.length === 1,
      `${label} index`,
    );
    contractAssert(
      indexes[0].parameters[0].type.kind === ts.SyntaxKind.StringKeyword,
      `${label} string keys`,
    );
    json(indexes[0].type);
    ast.replace(indexes[0].type, "JsonValueApi");
  }
  function enumValues(node) {
    if (ts.isUnionTypeNode(node)) return node.types.flatMap(enumValues);
    if (ts.isLiteralTypeNode(node)) {
      return [
        ts.isStringLiteral(node.literal)
          ? node.literal.text
          : node.literal.kind === ts.SyntaxKind.TrueKeyword
            ? true
            : undefined,
      ];
    }
    // Orval also emits a const object with a typeof/keyof indexed-access alias.
    // Parentheses around typeof are syntax only, e.g. (typeof Kind)[keyof typeof Kind].
    const objectType = ts.isIndexedAccessTypeNode(node)
      ? ast.type(node.objectType)
      : undefined;
    contractAssert(
      ts.isIndexedAccessTypeNode(node) &&
        ts.isTypeQueryNode(objectType) &&
        ts.isTypeOperatorNode(node.indexType) &&
        node.indexType.operator === ts.SyntaxKind.KeyOfKeyword &&
        ts.isTypeQueryNode(node.indexType.type) &&
        objectType.exprName.getText(ast.file) ===
          node.indexType.type.exprName.getText(ast.file),
      "operation enum alias",
    );
    const values = ast.value(
      ast.values.get(objectType.exprName.getText(ast.file)),
    );
    contractAssert(
      ts.isObjectLiteralExpression(values),
      "operation enum values",
    );
    return values.properties.map((property) => {
      contractAssert(
        ts.isPropertyAssignment(property) &&
          ts.isStringLiteral(property.initializer),
        "operation enum member",
      );
      return property.initializer.text;
    });
  }
  function operation(node, schema, label = "operation") {
    contractAssert(schema && typeof schema === "object", `${label} schema`);
    if (schema["x-json-value"]) {
      json(node);
      ast.replace(node, "JsonValueApi");
      return;
    }
    let value = ast.type(node);
    const hasNull = ts.isUnionTypeNode(value) && value.types.some(isNull);
    if (hasNull) {
      contractAssert(
        schema["x-nullable"] && value.types.length === 2,
        `${label} nullable`,
      );
      value = ast.type(value.types.find((type) => !isNull(type)));
    }
    if (schema.enum) {
      const entries = enumValues(value);
      contractAssert(
        entries.length === schema.enum.length &&
          entries.every((entry, index) => entry === schema.enum[index]),
        `${label} enum type`,
      );
    } else if (schema.type === "string") {
      string(value);
    } else if (schema.type === "array") {
      contractAssert(ts.isArrayTypeNode(value), `${label} array type`);
      operation(value.elementType, schema.items, `${label} item`);
    } else if (schema.type === "object" && schema.properties) {
      contractAssert(
        schema.additionalProperties === false &&
          (ts.isTypeLiteralNode(value) || ts.isInterfaceDeclaration(value)),
        `${label} closed object type`,
      );
      const fields = contractFields(
        value.members,
        Object.keys(schema.properties),
        label,
      );
      for (const [name, property] of Object.entries(schema.properties)) {
        operation(
          field(fields, name, !schema.required?.includes(name)),
          property,
          `${label}.${name}`,
        );
      }
    } else {
      contractAssert(schema.type === "object", `${label} supported type`);
      record(value, label);
    }
    if (schema["x-nullable"] && !hasNull) ast.append(node, " | null");
  }
  for (const [index, branch] of union.types.entries()) {
    const shape = ast.type(branch);
    contractAssert(
      ts.isTypeLiteralNode(shape) || ts.isInterfaceDeclaration(shape),
      `snapshot type branch ${index}`,
    );
    const fields = contractFields(
      shape.members,
      snapshotBranchFields[index],
      `snapshot type branch ${index}`,
    );
    string(field(fields, "description", true));
    if (index === 0) {
      const items = ast.type(field(fields, "items", false));
      contractAssert(ts.isArrayTypeNode(items), "snapshot items array type");
      string(field(fields, "source_revision", true));
      nullable(field(fields, "parent_version_id", true));
      record(field(fields, "metadata", true), "snapshot metadata");
    } else {
      nullable(field(fields, "base_version_id", false));
      string(field(fields, "tag", true));
      if (index === 1) {
        const array = ast.type(field(fields, "operations", false));
        contractAssert(ts.isArrayTypeNode(array), "operations array type");
        operation(array.elementType, operationSchema);
      } else {
        const restore = field(fields, "restore_from", false);
        json(restore);
        ast.replace(ast.type(restore), "Exclude<JsonValueApi, null>");
      }
    }
  }
  return ast.finish();
}

// A TS index signature covers named keys too (unlike additionalProperties).
// Include those field types and optional undefined, without widening to any or
// unknown, dropping fields, or changing runtime validation of dynamic values.
function repairGeneratedIndexSignatures(source) {
  const ast = contractAst(source);
  for (const [name, valueType, fields] of [
    [
      "ModelHubOptimizeDatasetPromptTemplateExploreCreate200ResultsItem",
      "number",
      ["id", "input", "output", "right_answer"],
    ],
    [
      "ModelHubOptimizeDatasetRightAnswersCreate200ResultsItem",
      "number",
      ["id", "input", "output", "right_answer"],
    ],
    [
      "UsageLedgerV1EventsCreateBodyEventsItemAttributes",
      "string",
      [
        "credential_type",
        "request_id",
        "model",
        "task_disposition",
        "occurred_at_source",
      ],
    ],
  ]) {
    const shape = ast.type(ast.types.get(name));
    contractAssert(ts.isTypeLiteralNode(shape), `${name} indexed object`);
    const indexes = shape.members.filter(ts.isIndexSignatureDeclaration);
    const properties = shape.members.filter(ts.isPropertySignature);
    contractFields(properties, fields, name);
    contractAssert(
      indexes.length === 1 &&
        indexes[0].type.getText(ast.file) === valueType &&
        shape.members.length === properties.length + 1 &&
        properties.every((field) => field.questionToken),
      `${name} index and optional fields`,
    );
    ast.replace(
      indexes[0].type,
      [
        ...new Set([
          valueType,
          ...properties.map((field) => field.type.getText(ast.file)),
          "undefined",
        ]),
      ].join(" | "),
    );
  }
  return ast.finish();
}
// END structural contract repairs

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
  fs.writeFileSync(apiOutputPath, api);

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

    // BEGIN F44 optional owners types
    // tfc.settings.openapi always advertises these; runtime remains default-OFF.
    for (const field of ["created_by", "created_by_name"]) {
      schemas = assertReplaceInNamedBlock(
        schemas,
        "export interface DatasetListItemApi {",
        `${field}?: string;`,
        `${field}?: string | null;`,
        `DatasetListItemApi.${field} optional nullable`,
      );
    }
    // The pre-existing nullable folder UUID loses x-nullable in Orval too.
    schemas = assertReplaceInNamedBlock(
      schemas,
      "export interface DatasetListItemApi {",
      "folder_id: string;",
      "folder_id: string | null;",
      "DatasetListItemApi.folder_id required nullable",
    );
    // END F44 optional owners types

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
      "SpanListColumnConfigApiSettings",
      "SpanListColumnConfigApiChoicesMap",
      "SpanListColumnConfigApiAnnotators",
      "TraceObserveColumnConfigApiSettings",
      "TraceObserveColumnConfigApiChoicesMap",
      "TraceObserveColumnConfigApiAnnotators",
      "EvalRollupSpanApiValue",
      "EvalRollupEvalApiChoicesMap",
      "EvalRollupEvalApiAggregate",
      "DatasetVersionItemCreateApiExpected",
      "DatasetVersionItemReadApiExpected",
      "ExternalRunBindingApiBindingConfig",
      "ExternalRunBindingApiPromptMessages",
      "ExternalRunBindingApiConfigSnapshot",
      "ExternalRunBindingApiChoiceScores",
      "ExternalRunResultApiOutput",
      "ExternalRunResultApiError",
      "ExternalRunResultApiTokenUsage",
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

    for (const alias of [
      "DatasetVersionItemCreateApiInput",
      "DatasetVersionItemReadApiInput",
    ]) {
      schemas = assertReplace(
        schemas,
        `export type ${alias} = { [key: string]: unknown };`,
        `export type ${alias} = Exclude<JsonValueApi, null>;`,
        `${alias} excludes top-level null`,
      );
    }
    for (const alias of [
      "DatasetVersionItemCreateApiMetadata",
      "DatasetVersionItemReadApiMetadata",
      "RunComparisonRequestApiMetadataEquals",
      "ComparisonSelectionApiMetadataEquals",
      "HttpExperimentConfigOutputApiVariableMapping",
    ]) {
      schemas = assertReplaceInNamedBlock(
        schemas,
        `export type ${alias} = {`,
        "[key: string]: { [key: string]: unknown }",
        "[key: string]: JsonValueApi",
        `${alias} JSON values`,
      );
    }
    schemas = repairDatasetSnapshotTypes(
      schemas,
      swagger.definitions.DatasetVersionOperation,
    );
    schemas = repairGeneratedIndexSignatures(schemas);

    // The endpoint Test response is any JSON, but its legacy Swagger field
    // has no x-json-value description for the jsonAlias rewrite above.
    schemas = assertReplace(
      schemas,
      "export type HttpEndpointTestResultApiResponse = { [key: string]: unknown };",
      "export type HttpEndpointTestResultApiResponse = JsonValueApi;",
      "HttpEndpointTestResultApiResponse recursive JSON value",
    );
    schemas = assertReplaceInNamedBlock(
      schemas,
      "export type HttpEndpointTestRequestApiMapping = {",
      "[key: string]: string",
      "[key: string]: string | null",
      "HttpEndpointTestRequestApiMapping nullable values",
    );

    for (const [typeName, fields] of [
      [
        "DatasetVersionItemCreateApi",
        [
          "example_id",
          "external_id",
          "source_trace_id",
          "source_span_id",
          "legacy_row_id",
        ],
      ],
    ]) {
      for (const field of fields) {
        schemas = assertReplaceInNamedBlock(
          schemas,
          `export interface ${typeName} {`,
          `${field}?: string;`,
          `${field}?: string | null;`,
          `${typeName}.${field} nullable`,
        );
      }
    }

    for (const alias of [
      "ExternalRunCreateRequestApiModelConfig",
      "ExternalRunCreateRequestApiMetadata",
      "ExternalRunHeaderApiModelConfig",
      "ExternalRunHeaderApiMetadata",
      "OutputDiffSideApiOutputPreview",
    ]) {
      if (alias === "OutputDiffSideApiOutputPreview") {
        schemas = assertReplace(
          schemas,
          `export type ${alias} = { [key: string]: unknown };`,
          `export type ${alias} = JsonValueApi;`,
          `${alias} recursive JSON value`,
        );
        continue;
      }
      schemas = assertReplace(
        schemas,
        `export type ${alias} = {[key: string]: unknown};`,
        `export type ${alias} = { [key: string]: JsonValueApi };`,
        `${alias} recursive JSON object values`,
      );
    }
    for (const [typeName, fields] of [
      ["HttpExperimentConfigOutputApi", ["id"]],
      [
        "HttpEndpointTestRequestApi",
        ["transform", "dataset_id", "row_id", "trace_context"],
      ],
      [
        "HttpEndpointTestResultApi",
        ["status", "traceparent", "echoed", "error"],
      ],
      ["ExternalRunCreateRequestApi", ["experiment_id"]],
      [
        "ExternalRunHeaderApi",
        [
          "ordinal",
          "label",
          "app_url",
          "experiment_id",
          "started_at",
          "completed_at",
        ],
      ],
      [
        "ExternalRunBindingApi",
        [
          "binding_model",
          "criteria",
          "model",
          "output_type_normalized",
          "pass_threshold",
        ],
      ],
      [
        "ExternalRunResultApi",
        ["trace_id", "root_span_id", "latency_ms", "cost"],
      ],
      ["ExternalRunScoreApi", ["value", "explanation", "trace_id", "span_id"]],
      ["ExternalRunItemReceiptApi", ["trace_id", "root_span_id"]],
      [
        "DatasetVersionReadApi",
        ["parent_version", "created_by", "organization", "workspace"],
      ],
      ["DatasetVersionItemReadApi", ["external_id", "legacy_row"]],
      ["RunComparisonRequestApi", ["passing_score"]],
      ["ReleaseGateReportApi", ["passing_score"]],
      ["ReleaseGateBlockerApi", ["example_id", "trial_number"]],
      [
        "RunAggregateApi",
        ["score_average", "score_min", "score_max", "pass_count", "pass_rate"],
      ],
      [
        "TrialAggregateApi",
        ["score_average", "score_min", "score_max", "score_stddev"],
      ],
      ["TrialDeltaAggregateApi", ["delta_average", "delta_stddev"]],
      [
        "RunCaseComparisonApi",
        [
          "baseline_status",
          "candidate_status",
          "baseline_score",
          "candidate_score",
          "score_delta",
          "missing_side",
        ],
      ],
      ["RunTraceReferenceApi", ["trace_id", "root_span_id"]],
      ["RunCaseTraceReferencesApi", ["baseline", "candidate"]],
      [
        "OutputDiffSideApi",
        [
          "item_id",
          "status",
          "output_digest",
          "output_bytes",
          "output_preview",
        ],
      ],
      ["OutputDiffComparisonApi", ["missing_side", "changed_path_count"]],
      ["ComparisonSelectionApi", ["split_name"]],
    ]) {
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
      "TraceObserveListResultApiTableItem",
      "SpanPrototypeListResultApiTableItem",
      "SpanObserveListResultApiTableItem",
      "TraceVoiceCallListResponseApiResultsItem",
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

    // shared-edit(F46): a copy preview has no persisted dataset ID yet.
    schemas = assertReplaceInNamedBlock(
      schemas,
      "export interface DatasetTransferResultApi {",
      "\n  dataset_id: string;",
      "\n  dataset_id: string | null;",
      "DatasetTransferResultApi.dataset_id nullable",
    );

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
      "AgentccProviderCredentialCreateApiExtraConfig",
      "AgentccProviderCredentialUpdateApiExtraConfig",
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

    // Swagger 2 x-nullable is lost by Orval. Keep the explicit task-details
    // response aligned with legacy nullable fields and absent sampling policies.
    for (const [typeName, fields] of Object.entries({
      EvalTaskDetailsResultApi: [
        "name",
        "project_name",
        "status",
        "filters_applied",
        "spans_limit",
        "sampling_rate",
        "sampling_policy",
        "last_run",
        "run_type",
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
          new RegExp(`(^\\s*${field}\\??: [^;]+)(;)$`, "m"),
          "$1 | null$2",
          `${typeName}.${field} nullable`,
        );
      }
    }

    fs.writeFileSync(schemasOutputPath, schemas);
  }

  if (fs.existsSync(zodOutputPath)) {
    let zod = fs.readFileSync(zodOutputPath, "utf8");

    // BEGIN F44 optional owners zod
    for (const [field, parser] of [
      ["created_by", "zod.string().uuid()"],
      ["created_by_name", "zod.string()"],
    ]) {
      zod = assertReplaceInNamedBlock(
        zod,
        "export const ModelHubDevelopsGetDatasetsListResponse = zod.object({",
        `"${field}": ${parser}.optional(),`,
        `"${field}": ${parser}.nullable().optional(),`,
        `DatasetListItemApi.${field} optional nullable`,
      );
    }
    zod = assertReplaceInNamedBlock(
      zod,
      "export const ModelHubDevelopsGetDatasetsListResponse = zod.object({",
      '"folder_id": zod.string().uuid(),',
      '"folder_id": zod.string().uuid().nullable(),',
      "DatasetListItemApi.folder_id required nullable",
    );
    // END F44 optional owners zod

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
      ['"built_at": zod.string().datetime({"offset":true})', "built_at"],
      ['"hash": zod.string().min(1)', "hash"],
      ['"parent_id": zod.string().uuid()', "parent_id"],
      [
        '"derived_from_agent_version_id": zod.string().uuid()',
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
    for (const response of VERSIONS_RESPONSES.filter(
      (name) => name !== "SimulateApiHarnessEnvironmentsDraftsResponse",
    )) {
      zod = assertReplaceRegexInNamedBlock(
        zod,
        `export const ${response} =`,
        /("locked_versions": zod\.array\(\s*zod\.object\(\{\s*"id": zod\.string\(\)\.uuid\(\),\s*"label": zod\.string\(\)\.min\(1\))\.nullable\(\)/,
        "$1",
        `${response}.locked_versions.label required`,
      );
    }
    // Only agent versions are checked, hold credentials or can be picked.
    for (const response of VERSIONS_RESPONSES) {
      for (const [pattern, label] of [
        [
          /("preflight_report": zod\.object\(\{\s*\}\)\.passthrough\(\)(?:\.describe\([^)]*\))?)/g,
          "preflight_report",
        ],
        [
          /("preflighted_at": zod\.string\(\)\.datetime\(\{[^}]*\}\))/g,
          "preflighted_at",
        ],
        [
          /("check_started_at": zod\.string\(\)\.datetime\(\{[^}]*\}\)(?:\.describe\([^)]*\))?)/g,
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
          /("source": zod\.object\(\{\s*\}\)\.passthrough\(\)(?:\.describe\([^)]*\))?)/g,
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
      '"expected_parent_id": zod.string().uuid()',
      '"expected_parent_id": zod.string().uuid().nullable()',
      "SimulateApiHarnessEnvironmentsDraftsSaveDraftsBody.expected_parent_id nullable",
    );
    zod = assertReplaceInNamedBlock(
      zod,
      "export const SimulateApiHarnessEnvironmentsVersionsMoveDefaultBody =",
      '"expected_default_id": zod.string().uuid()',
      '"expected_default_id": zod.string().uuid().nullable()',
      "SimulateApiHarnessEnvironmentsVersionsMoveDefaultBody.expected_default_id nullable",
    );
    zod = assertReplaceInNamedBlock(
      zod,
      "export const SimulateApiHarnessEnvironmentsVersionsVersionDiffResponse =",
      `"diff": zod.object({

}).passthrough()`,
      `"diff": zod.object({

}).passthrough().nullable()`,
      "SimulateApiHarnessEnvironmentsVersionsVersionDiffResponse.diff nullable",
    );
    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const SimulateApiHarnessEnvironmentsVersionsVersionDiffResponse =",
      /("snapshot_diff": zod\.object\(\{\s*\}\)\.passthrough\(\))\.optional\(\)/g,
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
          /("(?:environment_diff|summary)": zod\.object\(\{\s*\}\)\.passthrough\(\))/g,
          "documents",
        ],
        [
          /("(?:from_environment_version_id|card_message_id)": zod\.string\(\)\.uuid\(\))/g,
          "ids",
        ],
        [
          // One level of nesting: an error's problems are objects too.
          /("(?:trigger_agent_version|base_agent_version|base_environment_version|base_suite_version|result_environment_version|result_suite_version|replaced_by|error|answered_by)": zod\.object\(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}\))/g,
          "objects",
        ],
        [
          /("(?:closed_at|answered_at)": zod\.string\(\)\.datetime\(\{[^}]*\}\))/g,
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
        /("(?:agent|environment|suite)_version_id": zod\.string\(\)\.uuid\(\))\.optional\(\)/g,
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
      zod.record(jsonValueSchema),
    ]),
  );`,
      "recursive JSON zod schema",
    );
    zod = assertReplaceRegex(
      zod,
      /(export const ApiTracesSpanAttributeDetailListResponse = zod\.object\(\{[\s\S]*?"top_values": zod\.array\(zod\.object\(\{\n {2}"value": )zod\.object\(\{\n\n\}\)\.passthrough\(\)\.describe\('Any valid JSON value\.'\),/,
      "$1jsonValueSchema.describe('Any valid JSON value.'),",
      "SpanAttributeTopValue zod value → recursive JSON value",
    );
    zod = assertReplaceRegex(
      zod,
      /(export const ApiTracesSpanAttributeValuesListResponse = zod\.object\(\{[\s\S]*?"result": zod\.array\(zod\.object\(\{\n {2}"value": )zod\.object\(\{\n\n\}\)\.passthrough\(\)\.describe\('Any valid JSON value\.'\),/,
      "$1jsonValueSchema.describe('Any valid JSON value.'),",
      "SpanAttributeValue zod value → recursive JSON value",
    );
    zod = assertReplaceRegex(
      zod,
      /(export const TracerDashboardFilterValuesResponse = zod\.object\(\{[\s\S]*?"values": zod\.array\(zod\.object\(\{\n {2}"value": )zod\.object\(\{\n\n\}\)\.passthrough\(\)\.describe\('Any valid JSON value\.'\),/,
      "$1jsonValueSchema.describe('Any valid JSON value.'),",
      "DashboardFilterValueOption zod value → recursive JSON value",
    );

    // HTTP readback mappings carry column references and JSON values, not
    // just objects. Both detail responses inline HttpExperimentConfigOutput;
    // the create response currently returns a string ID, not http_configs.
    for (const responseName of [
      "ModelHubExperimentsV2ReadResponse",
      "ModelHubExperimentsV2UpdateResponse",
    ]) {
      const declaration = `export const ${responseName} = zod.object({`;
      zod = assertReplaceRegexInNamedBlock(
        zod,
        declaration,
        /zod\.object\(\{\s*\}\)\.passthrough\(\)(?=(?:\.(?:optional|nullish|nullable)\(\)|\.default\([^)]*\))*\.describe\('Any valid JSON value\.'\))/g,
        "jsonValueSchema",
        `${responseName} HTTP mapping values → recursive JSON value`,
      );
      zod = assertReplaceRegexInNamedBlock(
        zod,
        declaration,
        /("http_configs": zod\.array\(zod\.object\(\{\s*"id": zod\.string\(\)\.uuid\(\))\.optional\(\)/,
        "$1.nullish()",
        `${responseName}.http_configs.id nullable`,
      );
    }

    // Orval also drops x-nullable from the endpoint Test request/diagnostics.
    const httpTestBody =
      "export const ModelHubR4EndpointsTestCreateBody = zod.object({";
    for (const [field, schema] of [
      ["transform", "zod.object({\n\n}).passthrough()"],
      ["dataset_id", "zod.string().uuid()"],
      ["row_id", "zod.string().uuid()"],
      ["trace_context", "zod.object({\n\n}).passthrough()"],
    ]) {
      zod = assertReplaceInNamedBlock(
        zod,
        httpTestBody,
        `"${field}": ${schema}.optional()`,
        `"${field}": ${schema}.nullish()`,
        `ModelHubR4EndpointsTestCreateBody.${field} nullable`,
      );
    }
    zod = assertReplaceInNamedBlock(
      zod,
      httpTestBody,
      '"mapping": zod.record(zod.string(), zod.string()).optional()',
      '"mapping": zod.record(zod.string(), zod.string().nullable()).optional()',
      "ModelHubR4EndpointsTestCreateBody.mapping nullable values",
    );
    const httpTestResponse =
      "export const ModelHubR4EndpointsTestCreateResponse = zod.object({";
    // This JSONField has no x-json-value marker. Restrict the rewrite to the
    // named result.response field; request/header objects stay object-only.
    zod = assertReplaceRegexInNamedBlock(
      zod,
      httpTestResponse,
      /("response": )zod\.object\(\{\s*\}\)\.passthrough\(\)/,
      "$1jsonValueSchema",
      "ModelHubR4EndpointsTestCreateResponse.response recursive JSON value",
    );
    for (const [field, schema] of [
      ["status", "zod.number()"],
      ["traceparent", "zod.string()"],
      ["echoed", "zod.string().min(1)"],
      ["error", "zod.string().min(1)"],
    ]) {
      zod = assertReplaceInNamedBlock(
        zod,
        httpTestResponse,
        `"${field}": ${schema}`,
        `"${field}": ${schema}.nullable()`,
        `ModelHubR4EndpointsTestCreateResponse.${field} nullable`,
      );
    }

    // Provider settings carry scalar values too (weight, api_path_prefix),
    // not just objects. Preserve JsonValueField's contract in Orval output.
    for (const bodyName of [
      "AgentccProviderCredentialsCreateBody",
      "AgentccProviderCredentialsUpdateBody",
      "AgentccProviderCredentialsPartialUpdateBody",
    ]) {
      zod = assertReplaceRegexInNamedBlock(
        zod,
        `export const ${bodyName} = zod.object({`,
        /zod\.object\(\{\n\n\}\)\.passthrough\(\)(?=(?:\.(?:optional|nullish|nullable)\(\)|\.default\([^)]*\))*\.describe\('Any valid JSON value\.'\))/g,
        "jsonValueSchema",
        `${bodyName} settings → recursive JSON value`,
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
        /zod\.object\(\{\n\n\}\)\.passthrough\(\)(?=(?:\.(?:optional|nullish|nullable)\(\)|\.default\([^)]*\))*\.describe\('Any valid JSON value\.'\))/g,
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
      /zod\.object\(\{\n\n\}\)\.passthrough\(\)(?=(?:\.(?:optional|nullish|nullable)\(\)|\.default\([^)]*\))*\.describe\('Any valid JSON value\.'\))/g,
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
        /zod\.object\(\{\n\n\}\)\.passthrough\(\)(?=(?:\.(?:optional|nullish|nullable)\(\)|\.default\([^)]*\))*\.describe\('Any valid JSON value\.'\))/g,
        "jsonValueSchema",
        `${exportName} JSON cells → recursive JSON value`,
      );
    }
    const externalRunExports = [
      "ExternalExperimentRunsCreateBody",
      "ExternalExperimentRunsCreateResponse",
      "ExternalExperimentRunResultsIngestBody",
      "ExternalExperimentRunResultsIngestResponse",
    ];
    for (const exportName of externalRunExports) {
      const declaration = `export const ${exportName} = zod.object({`;
      if (exportName !== "ExternalExperimentRunsCreateBody") {
        zod = assertReplaceRegexInNamedBlock(
          zod,
          declaration,
          /zod\.object\(\{\n\n\}\)\.passthrough\(\)(?=(?:\.(?:optional|nullish|nullable)\(\)|\.default\([^)]*\))*\.describe\('Any valid JSON value\.'\))/g,
          "jsonValueSchema",
          `${exportName} arbitrary JSON values`,
        );
      }
      if (exportName !== "ExternalExperimentRunResultsIngestBody") {
        zod = assertReplaceInNamedBlock(
          zod,
          declaration,
          "zod.record(zod.string(), zod.unknown())",
          "zod.record(zod.string(), jsonValueSchema)",
          `${exportName} JSON object values`,
        );
      }
      const nullableFields =
        exportName === "ExternalExperimentRunsCreateBody"
          ? ["experiment_id"]
          : exportName === "ExternalExperimentRunResultsIngestBody"
            ? [
                "trace_id",
                "root_span_id",
                "span_id",
                "value",
                "explanation",
                "latency_ms",
                "cost",
              ]
            : [
                "ordinal",
                "label",
                "app_url",
                "experiment_id",
                "started_at",
                "completed_at",
                "binding_model",
                "criteria",
                "model",
                "output_type_normalized",
                "pass_threshold",
                ...(exportName.endsWith("IngestResponse")
                  ? [
                      "trace_id",
                      "root_span_id",
                      "span_id",
                      "value",
                      "explanation",
                    ]
                  : []),
              ];
      for (const field of nullableFields) {
        zod = assertReplaceRegexInNamedBlock(
          zod,
          declaration,
          // Object-valued fields (e.g. a created_by {id, name} summary) take
          // .nullable() after their closing brace, not on the opening line.
          new RegExp(
            `("${field}": zod\\.(?:object\\(\\{\\n[\\s\\S]*?\\n\\}\\)[^\\n,]*|[^\\n]+?))(,?)$`,
            "gm",
          ),
          "$1.nullable()$2",
          `${exportName}.${field} nullable`,
        );
      }
    }

    for (const [exportName, anchors] of [
      [
        "ExternalExperimentRunsCreateBody",
        [
          [/("trial_number": [^\n]+)\n\}\)\)/, "$1\n}).strict())"],
          [/("metadata": [^\n]+)\n\}\)/, "$1\n}).strict()"],
        ],
      ],
      [
        "ExternalExperimentRunResultsIngestBody",
        [
          [/("span_id": [^\n]+)\n\}\)\)/, "$1\n}).strict())"],
          [
            /(\.default\(externalExperimentRunResultsIngestBodyItemsItemScoreRefsDefault\))\n\}\)\)/,
            "$1\n}).strict())",
          ],
          [
            /(\.max\(externalExperimentRunResultsIngestBodyItemsMax\))\n\}\)/,
            "$1\n}).strict()",
          ],
        ],
      ],
    ]) {
      for (const [pattern, replacement] of anchors) {
        zod = assertReplaceRegexInNamedBlock(
          zod,
          `export const ${exportName} = zod.object({`,
          pattern,
          replacement,
          `${exportName} rejects unknown nested/request fields`,
        );
      }
    }

    for (const [exportName, nullableFields] of [
      [
        "ModelHubDatasetsVersionsListResponse",
        ["parent_version", "created_by", "organization", "workspace"],
      ],
      [
        "ModelHubDatasetsVersionsReadResponse",
        [
          "parent_version",
          "created_by",
          "organization",
          "workspace",
          "external_id",
          "legacy_row",
        ],
      ],
      ["ExperimentRunsCompareBody", ["passing_score"]],
      [
        "ExperimentRunsCompareResponse",
        [
          "score_average",
          "score_min",
          "score_max",
          "pass_count",
          "pass_rate",
          "baseline_status",
          "candidate_status",
          "baseline_score",
          "candidate_score",
          "score_delta",
          "missing_side",
          "score_stddev",
          "delta_average",
          "delta_stddev",
          "trace_id",
          "root_span_id",
          "passing_score",
          "item_id",
          "output_digest",
          "output_bytes",
          "changed_path_count",
          "split_name",
        ],
      ],
    ]) {
      for (const field of nullableFields) {
        zod = assertReplaceRegexInNamedBlock(
          zod,
          `export const ${exportName} = zod.object({`,
          // Object-valued fields (e.g. a created_by {id, name} summary) take
          // .nullable() after their closing brace, not on the opening line.
          new RegExp(
            `("${field}": zod\\.(?:object\\(\\{\\n[\\s\\S]*?\\n\\}\\)[^\\n,]*|[^\\n]+?))(,?)$`,
            "gm",
          ),
          "$1.nullable()$2",
          `${exportName}.${field} nullable`,
        );
      }
    }
    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const ExperimentRunsCompareResponse = zod.object({",
      /("(?:baseline|candidate)": zod\.object\(\{\n\s*"run_item_id":[\s\S]*?\n\s*\}\))/g,
      "$1.nullable()",
      "missing comparison trace references are nullable",
    );
    for (const field of ["max_regressions", "trial_number"]) {
      zod = assertReplaceRegexInNamedBlock(
        zod,
        "export const ExperimentRunsCompareBody = zod.object({",
        new RegExp(`("${field}": zod\\.number\\(\\))`, "g"),
        "$1.int()",
        `release gate ${field} is an integer`,
      );
    }
    for (const [anchor, replacement] of [
      [/("trial_number": [^\n]+)\n\}\)\)/, "$1\n}).strict())"],
      [
        /(\.default\(experimentRunsCompareBodyReleaseGateCriticalCasesDefault\))\n\}\)\.optional\(\)/,
        "$1\n}).strict().optional()",
      ],
      [
        /("diff_case": zod\.object\(\{\n[\s\S]*?\n\}\))\.optional\(\)/,
        "$1.strict().optional()",
      ],
      [/\n\}\)(\s*)$/, "\n}).strict()$1"],
    ]) {
      zod = assertReplaceRegexInNamedBlock(
        zod,
        "export const ExperimentRunsCompareBody = zod.object({",
        anchor,
        replacement,
        "release gate rejects unknown request and nested fields",
      );
    }
    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const ExperimentRunsCompareResponse = zod.object({",
      /("blockers": zod\.array\(zod\.object\(\{\n\s*"example_id": [^\n]+?)(,?)\n(\s*"trial_number": [^\n]+?)(,?)\n/g,
      "$1.nullable()$2\n$3.nullable()$4\n",
      "release gate empty-plan blocker preserves null identity",
    );
    // metadata_equals values are any JSON value (JsonValueField), at most 20 keys (the serializer's limit).
    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const ExperimentRunsCompareBody = zod.object({",
      /("metadata_equals": zod\.record\(zod\.string\(\), )zod\.object\(\{\n\n\}\)\.passthrough\(\)(\.describe\('Any valid JSON value\.'\)\))\.optional\(\)/,
      "$1jsonValueSchema$2.refine((value) => Object.keys(value).length <= 20, { message: 'metadata_equals supports at most 20 keys' }).optional()",
      "comparison metadata selector holds at most 20 JSON values",
    );
    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const ExperimentRunsCompareResponse = zod.object({",
      /zod\.object\(\{\n\n\}\)\.passthrough\(\)(?=\.describe\('Any valid JSON value\.'\))/g,
      "jsonValueSchema",
      "comparison output previews and selection metadata are JSON values",
    );
    // The output diff sides' status is a nullable string; the cases' status enums stay required.
    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const ExperimentRunsCompareResponse = zod.object({",
      /("status": zod\.string\(\)\.min\(1\))(,?)$/gm,
      "$1.nullable()$2",
      "output diff side status nullable",
    );
    const versionRead =
      "export const ModelHubDatasetsVersionsReadResponse = zod.object({";
    zod = assertReplaceRegexInNamedBlock(
      zod,
      versionRead,
      /zod\.object\(\{\n\n\}\)\.passthrough\(\)(?=(?:\.(?:optional|nullish|nullable)\(\)|\.default\([^)]*\))*\.describe\('Any valid JSON value\.'\))/g,
      "jsonValueSchema",
      "dataset item expected and metadata JSON values",
    );
    zod = assertReplaceInNamedBlock(
      zod,
      versionRead,
      "zod.object({\n\n}).passthrough().optional().describe('Any non-null JSON value; nested nulls are allowed.')",
      "jsonValueSchema.refine((value) => value !== null).optional().describe('Any non-null JSON value; nested nulls are allowed.')",
      "dataset read input preserves non-null JSON values",
    );

    zod = repairDatasetSnapshotZod(
      zod,
      swagger.definitions.DatasetVersionOperation,
    );
    const conversationEvidenceResponse =
      "export const TracerInternalErrorFeedV2AttemptsConversationEvidenceCreateResponse = zod.object({";
    zod = assertReplaceRegexInNamedBlock(
      zod,
      conversationEvidenceResponse,
      /zod\.object\(\{\n\n\}\)\.passthrough\(\)(?=(?:\.(?:optional|nullish|nullable)\(\)|\.default\([^)]*\))*\.describe\('Any valid JSON value\.'\))/g,
      "jsonValueSchema",
      "conversation evidence JSON values → recursive JSON value",
    );
    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const TracerInternalErrorFeedV2AttemptsSimulationEvidenceCreateResponse = zod.object({",
      /zod\.object\(\{\n\n\}\)\.passthrough\(\)(?=(?:\.(?:optional|nullish|nullable)\(\)|\.default\([^)]*\))*\.describe\('Any valid JSON value\.'\))/g,
      "jsonValueSchema",
      "simulation evidence JSON values → recursive JSON value",
    );
    for (const [anchor, label] of [
      [/("end_time": zod\.string\(\)\.datetime\([^)]*\))/, "end_time"],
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
        /zod\.object\(\{\n\n\}\)\.passthrough\(\)(?=(?:\.(?:optional|nullish|nullable)\(\)|\.default\([^)]*\))*\.describe\('Any valid JSON value\.'\))/g,
        "jsonValueSchema",
        "evidence label values → recursive JSON value",
      );
      for (const [anchor, label] of [
        [/("project_id": zod\.string\(\)\.uuid\(\))/, "project_id"],
        [/("dataset_id": zod\.string\(\)\.uuid\(\))/, "dataset_id"],
        [/("agent_version_id": zod\.string\(\)\.uuid\(\))/, "agent_version_id"],
        [/("changed_since_import": zod\.boolean\(\))/, "changed_since_import"],
        [/("started_at": zod\.string\(\)\.datetime\([^)]*\))/, "started_at"],
        [/("ended_at": zod\.string\(\)\.datetime\([^)]*\))/, "ended_at"],
        [/("duplicate_of": zod\.object\(\{[^{}]*\}\))/, "duplicate_of"],
        [/("at": zod\.string\(\)\.datetime\([^)]*\))/, "turn at"],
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
      /zod\.object\(\{\n\n\}\)\.passthrough\(\)(?=(?:\.(?:optional|nullish|nullable)\(\)|\.default\([^)]*\))*\.describe\('Any valid JSON value\.'\))/g,
      "jsonValueSchema",
      "evidence case draft JSON values → recursive JSON value",
    );
    // Add sends a null draft id for a piece with no open draft.
    zod = assertReplaceRegexInNamedBlock(
      zod,
      "export const SimulateApiHarnessEnvironmentsEvidenceImportsAddEvidenceCasesBody = zod.object({",
      /("id": zod\.string\(\)\.uuid\(\))/g,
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
      '"expires_at": zod.string().datetime({"offset":true})',
      '"expires_at": zod.string().datetime({"offset":true}).nullable()',
      "AgentccApiKeysBulkListResponse.expires_at nullable",
    );

    // shared-edit(F46): preserve x-nullable without making the ID optional.
    zod = assertReplaceInNamedBlock(
      zod,
      "export const ModelHubDatasetsTransferCreateResponse = zod.object({",
      '"dataset_id": zod.string().uuid(),',
      '"dataset_id": zod.string().uuid().nullable(),',
      "ModelHubDatasetsTransferCreateResponse.dataset_id nullable",
    );

    // x-string-or-array: orval generates zod.object({}).passthrough() for these
    // fields. Use the unique description emitted by StringOrArrayField as anchor.
    zod = assertReplace(
      zod,
      `zod.object({\n\n}).passthrough().describe('Plain text string or array of content-part objects.')`,
      `zod.union([zod.string(), zod.array(zod.unknown())]).describe('Plain text string or array of content-part objects.')`,
      "x-string-or-array zod (required) → union(string, array)",
    );

    // x-string-or-object: orval generates zod.object({}).passthrough() for these
    // fields too. Use the unique description emitted by StringOrObjectField as anchor.
    zod = assertReplace(
      zod,
      `zod.object({\n\n}).passthrough().optional().describe('String or JSON object.')`,
      `zod.union([zod.string(), zod.object({}).passthrough()]).optional().describe('String or JSON object.')`,
      "x-string-or-object zod (optional) → union(string, object)",
    );
    zod = assertReplace(
      zod,
      `zod.object({\n\n}).passthrough().nullish().describe('String or JSON object.')`,
      `zod.union([zod.string(), zod.object({}).passthrough()]).nullish().describe('String or JSON object.')`,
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
      /zod\.object\(\{\n\n\}\)\.passthrough\(\)\.default\((\w+)\)\.describe\('String or JSON object\.'\)/g,
      "zod.union([zod.string(), zod.object({}).passthrough()]).default($1).describe('String or JSON object.')",
      "x-string-or-object zod (default) → union(string, object)",
    );
    // Required variant: kept for forward-compat. No StringOrObjectField is
    // currently declared without `required=False`, so this is intentionally
    // soft — silent no-op is fine because the optional variant above is the
    // one that locks today's behavior.
    zod = zod.replaceAll(
      `zod.object({\n\n}).passthrough().describe('String or JSON object.')`,
      `zod.union([zod.string(), zod.object({}).passthrough()]).describe('String or JSON object.')`,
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
      /("variable_keys": )zod\.object\(\{\s*\}\)\.passthrough\(\)/,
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
      /zod\.object\(\{\n\n\}\)\.passthrough\(\)(?=(?:\.(?:optional|nullish|nullable)\(\)|\.default\([^)]*\))*\.describe\('Any valid JSON value\.'\))/g,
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
    ]) {
      zod = assertReplaceRegexInNamedBlock(
        zod,
        taskDetailsDeclaration,
        new RegExp(
          `("${field}": zod\\.(?:string|number)\\(\\)(?:\\.(?:uuid|datetime)\\([^)]*\\))?)(?=,|\\n)`,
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
        /("expires_at": zod\.string\(\)\.datetime\(\{[^}]*\}\))/g,
        "$1.nullable()",
        `${name}.expires_at nullable`,
      );
    }
    fs.writeFileSync(zodOutputPath, zod);
  }
  // hook(F49): Preserve the source schema's nullable saved-view continuation.
  const savedViews = await import("./saved-view-contract.mjs");
  savedViews.normalizeSavedViewContract(schemaPath, outputDir);
  // hook(F82): Keep the row read's nullable and JSON cell values.
  const rowRead = await import("./row-read-contract.mjs");
  rowRead.normalizeRowReadContract(schemaPath, outputDir);
  await formatGeneratedFiles();
  normalizeGeneratedFileEndings();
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
