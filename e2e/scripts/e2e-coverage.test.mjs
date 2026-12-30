import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import {
  copyFileSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  realpathSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  AREA_OF_E2E_DIR,
  FE_AREA,
  buildPinnedIndex,
  classifyChange,
  classifyPath,
  createDiffParser,
  decide,
  detectHits,
  detectNewSurface,
  gitLines,
  gitText,
  globToRegExp,
  parseArgs,
  parseDiff,
  parseMarker,
  renderHuman,
  resolveBase,
} from "./e2e-coverage.mjs";
import { flowIdsAndAreas, readFlowSpecTexts } from "./flow-ids.mjs";

const readE2E = (rel) =>
  readFileSync(new URL(`../${rel}`, import.meta.url), "utf8");
const REAL_SPECS = [
  "flows/auth/login.spec.ts",
  "flows/evals/eval-task.spec.ts",
  "flows/observe/span-filter-parity.spec.ts",
  "flows/observe/trace-ingestion.spec.ts",
].map((file) => ({ file, text: readE2E(file) }));
const REAL_FLOWS = flowIdsAndAreas(
  readFlowSpecTexts(fileURLToPath(new URL("..", import.meta.url))),
);

test("globToRegExp handles **, *, and {a,b}", () => {
  assert.ok(
    globToRegExp("frontend/src/**/*.jsx").test("frontend/src/a/b/c.jsx"),
  );
  assert.ok(
    globToRegExp("**/tests/**").test("futureagi/tracer/tests/test_x.py"),
  );
  assert.ok(
    globToRegExp("futureagi/*/migrations/*.py").test(
      "futureagi/tracer/migrations/0001_a.py",
    ),
  );
  assert.ok(
    !globToRegExp("futureagi/*/migrations/*.py").test(
      "futureagi/ee/usage/migrations/0001_a.py",
    ),
  );
  assert.ok(globToRegExp("{a,b}/x").test("b/x"));
  assert.ok(!globToRegExp("frontend/src/*.jsx").test("frontend/src/a/b.jsx"));
});

test("globToRegExp handles nested {a,{b,c}} groups", () => {
  assert.ok(globToRegExp("a/{b,{c,d}}/e").test("a/b/e"));
  assert.ok(globToRegExp("a/{b,{c,d}}/e").test("a/c/e"));
  assert.ok(!globToRegExp("a/{b,{c,d}}/e").test("a/x/e"));
});

const cases = [
  ["api_contracts/openapi/swagger.json", "E0", null],
  ["README.md", "E1", null],
  [".github/workflows/e2e-ci.yml", "E2", null],
  ["futureagi/tracer/tests/test_eval_task.py", "E3", null],
  ["frontend/src/sections/evals/__tests__/x.test.jsx", "E3", null],
  ["e2e/flows/observe/trace-ingestion.spec.ts", "E3", null],
  ["futureagi/model_serving/api.py", "E4", null],
  ["futureagi/tfc/settings/base.py", "E5", null],
  ["futureagi/tracer/migrations/__init__.py", "E5", "observe"],
  ["agentcc-gateway/internal/anthropicfmt/x.go", "E6", "gateway"],
  ["agentcc-gateway/internal/providers/bedrock/client.go", "E6", "gateway"],
  ["frontend/src/theme/palette.js", "E7", null],
  ["docker-compose.yml", "B7", null],
  ["e2e/stack/docker-compose.e2e.yml", "B7", null],
  ["frontend/src/routes/sections/dashboard.jsx", "B1", null],
  ["frontend/src/pages/dashboard/alerts/index.jsx", "B1", null],
  [
    "frontend/src/sections/projects/LLMTracing/TraceFilterPanel.jsx",
    "B2",
    "observe",
  ],
  ["frontend/src/sections/projects/Alerts/common.js", "B2", "alerts"],
  ["frontend/src/components/traceDetail/SpanDetailPane.jsx", "B2", "observe"],
  ["frontend/src/sections/tasks/TaskList.jsx", "B2", "tasks"],
  ["frontend/src/sections/skills/library/SkillsLibraryView.jsx", "B2", "skills"],
  ["futureagi/model_hub/models/skills_hub.py", "E5", "skills"],
  ["futureagi/model_hub/selectors/skills_hub.py", "E5", "skills"],
  ["futureagi/model_hub/serializers/skills_hub.py", "B3", "skills"],
  ["futureagi/model_hub/services/skills_hub/drafts.py", "E5", "skills"],
  ["futureagi/model_hub/views/skills_hub.py", "B3", "skills"],
  ["futureagi/model_hub/views/skills_hub_v11.py", "B3", "skills"],
  ["futureagi/model_hub/urls_skills_hub.py", "E5", "skills"],
  ["futureagi/model_hub/urls_skills_hub_v11.py", "E5", "skills"],
  ["futureagi/model_hub/views/datasets.py", "B3", "datasets"],
  ["futureagi/model_hub/models/skills_hub_unrelated_name.py", "E5", "datasets"],
  ["futureagi/model_hub/tests/skills_hub/test_api_core.py", "E3", null],
  ["futureagi/tracer/urls.py", "B3", "observe"],
  ["futureagi/tracer/views/eval_task.py", "B3", "evals"],
  ["futureagi/model_hub/views/annotation_queues.py", "B3", "annotations"],
  ["futureagi/simulate/serializers/scenario.py", "B3", "simulate"],
  ["futureagi/simulate/migrations/0078_alk.py", "B4", "simulate"],
  [
    "futureagi/tracer/services/trajectdb/schema/002_core_tables.sql",
    "B4",
    "observe",
  ],
  ["fi-collector/pkg/server/server.go", "B5", "observe"],
  ["agentcc-gateway/internal/providers/openai/client.go", "B6", "gateway"],
  ["agentcc-gateway/internal/server/handlers.go", "B6", "gateway"],
  ["futureagi/tracer/services/trajectdb/query_service.py", "E5", "observe"],
  ["futureagi/tracer/services/trajectdb/query_builders/dashboard.py", "E5", "dashboards"],
  ["futureagi/tracer/services/trajectdb/query_builders/dashboard_base.py", "E5", "dashboards"],
  ["futureagi/tracer/services/trajectdb/query_builders/trace_list.py", "E5", "observe"],
  ["frontend/src/utils/format-number.js", "B2", null],
  ["agentcc-gateway/internal/plugins/cache/store.go", "B6", "gateway"],
  ["agentcc-gateway/internal/plugins/audit/x.go", "E6", "gateway"],
  ["frontend/src/components/chip/Chip.jsx", "E7", null],
  ["somefile.txt", "E9", null],
];
for (const [p, cls, area] of cases) {
  test(`classifyPath ${p} → ${cls}/${area}`, () => {
    assert.deepEqual(classifyPath(p), { cls, area });
  });
}

// Every tracked production module whose path looks like a test: `test_*.py` outside any `tests/`
// directory, and the two frontend API modules under a directory literally named `tests`. None of
// them may reach E3, or a real API change reports `EXEMPT (tests-only)` and passes undeclared.
const PRODUCTION_PATHS_THAT_LOOK_LIKE_TESTS = [
  ["futureagi/simulate/serializers/test_execution.py", "B3", "simulate"],
  [
    "futureagi/simulate/serializers/requests/test_execution.py",
    "B3",
    "simulate",
  ],
  [
    "futureagi/simulate/serializers/response/test_execution.py",
    "B3",
    "simulate",
  ],
  ["futureagi/simulate/models/test_execution.py", "E5", "simulate"],
  ["futureagi/simulate/services/test_executor.py", "E5", "simulate"],
  [
    "futureagi/simulate/temporal/activities/test_execution.py",
    "E5",
    "simulate",
  ],
  ["futureagi/simulate/temporal/types/test_execution.py", "E5", "simulate"],
  [
    "futureagi/simulate/temporal/workflows/test_execution_workflow.py",
    "E5",
    "simulate",
  ],
  ["futureagi/simulate/utils/test_execution.py", "E5", "simulate"],
  ["futureagi/simulate/utils/test_execution_utils.py", "E5", "simulate"],
  ["futureagi/ee/voice/tasks/test_monitor.py", "E5", "simulate"],
  [
    "futureagi/ai_tools/tools/evaluations/test_eval_template.py",
    "E5",
    "datasets",
  ],
  [
    "futureagi/ee/agenthub/eval_orchestrator/test_orchestrator.py",
    "E5",
    "prompts",
  ],
  ["futureagi/ee/experiments/src/agent/test_flow.py", "E5", "datasets"],
  [
    "futureagi/ee/experiments/src/agent/test_flow_halueval.py",
    "E5",
    "datasets",
  ],
  [
    "futureagi/ee/experiments/src/playground/test_conversation.py",
    "E5",
    "datasets",
  ],
  ["futureagi/ee/experiments/src/playground/test_rag.py", "E5", "datasets"],
  ["frontend/src/api/tests/testRuns.js", "B2", null],
  ["frontend/src/api/tests/testDetails.js", "B2", null],
];
for (const [p, cls, area] of PRODUCTION_PATHS_THAT_LOOK_LIKE_TESTS) {
  test(`classifyPath does not exempt production module ${p}`, () => {
    assert.deepEqual(classifyPath(p), { cls, area });
  });
}

test("genuine tests are still E3", () => {
  for (const p of [
    "futureagi/tracer/tests/test_eval_task.py",
    "futureagi/agent_playground/tests/views/test_graph.py",
    "frontend/src/x/__tests__/y.test.jsx",
    "frontend/src/pages/dashboard/settings/WorkspaceSettings/__tests__/workspace-general-no-workspace.test.jsx",
    "e2e/flows/observe/trace-ingestion.spec.ts",
    "futureagi/conftest.py",
  ])
    assert.equal(classifyPath(p).cls, "E3", p);
});

test("a serializer rename plus its frontend API module is not tests-only", () => {
  const r = classifyChange({
    fileDiffs: {
      "futureagi/simulate/serializers/test_execution.py": {
        status: "M",
        added: ['    run_name = serializers.CharField(source="name")'],
        removed: ["    name = serializers.CharField()"],
      },
      "frontend/src/api/tests/testRuns.js": {
        status: "M",
        added: ["  const { run_name } = resp.data;"],
        removed: ["  const { name } = resp.data;"],
      },
    },
    specs: REAL_SPECS,
    flowCatalog: REAL_FLOWS,
    titleType: "fix",
    body: null,
  });
  assert.notEqual(r.classification, "EXEMPT");
  assert.notEqual(r.verdict, "pass");
  assert.deepEqual(r.areas, ["simulate"]);
});

const SPEC = `
test('OBS-E2E-001: SDK trace appears', {tag:['@flow']}, async ({page, probe}) => {
  const SPAN_LIST_PATH = "/tracer/observation-span/list_spans_observe/";
  await page.goto('/dashboard/observe', { waitUntil: 'domcontentloaded' });
  await probe.tdb('SELECT count() AS n FROM spans WHERE trace_id = {t:String}', {});
  await probe.tdb('SELECT value FROM pg_model_hub_score WHERE id = {s:String}', {});
  await probe.pg('SELECT id FROM tracer_project WHERE name = $1', []);
  page.locator('.ag-row [col-id="trace_name"]');
  const url = \`/dashboard/observe/\${projectId}/llm-tracing?tab=traces\`;
});`;

test("buildPinnedIndex extracts endpoints, segments, tables and selectors per flow", () => {
  const idx = buildPinnedIndex([
    { file: "flows/observe/trace-ingestion.spec.ts", text: SPEC },
  ]);
  const lits = Object.fromEntries(idx.map((e) => [e.literal, e]));
  assert.equal(
    lits["/tracer/observation-span/list_spans_observe/"].flow,
    "OBS-E2E-001",
  );
  assert.equal(lits["list_spans_observe"].kind, "segment");
  assert.equal(lits["observation-span"].kind, "segment");
  assert.equal(lits["/dashboard/observe"].kind, "endpoint");
  assert.equal(lits["/dashboard/observe/"].kind, "endpoint");
  assert.equal(lits["spans"].kind, "table");
  // A mirrored table also pins the Postgres table it copies.
  assert.equal(lits["pg_model_hub_score"].kind, "table");
  assert.equal(lits["model_hub_score"].kind, "table");
  assert.equal(lits["tracer_project"].kind, "table");
  assert.equal(lits['col-id="trace_name"'].kind, "selector");
  assert.ok(!("/" in lits));
});

test("harness specs are indexed under a harness: label", () => {
  const idx = buildPinnedIndex([
    {
      file: "harness/mock-llm.spec.ts",
      text: `await req.post('/v1/chat/completions')`,
    },
  ]);
  assert.equal(
    idx.find((e) => e.literal === "/v1/chat/completions").flow,
    "harness:mock-llm.spec.ts",
  );
});

test("detectHits matches added/removed lines and urls.py segments", () => {
  const idx = buildPinnedIndex([
    { file: "flows/observe/x.spec.ts", text: SPEC },
  ]);
  const hits = detectHits(idx, {
    "frontend/src/components/traceDetail/SpanDetailPane.jsx": {
      status: "M",
      added: ['  <div col-id="trace_name">'],
      removed: [],
    },
    "futureagi/tracer/urls.py": {
      status: "M",
      added: [],
      removed: ['router.register(r"observation-span", ObservationSpanView)'],
    },
    "futureagi/tracer/models/x.py": {
      status: "M",
      added: ["x = 1"],
      removed: [],
    },
  });
  assert.deepEqual([...new Set(hits.map((h) => h.id))].sort(), ["OBS-E2E-001"]);
  assert.equal(hits.length, 2);
  assert.match(
    hits.find((h) => h.via.includes("urls.py")).via,
    /observation-span/,
  );
});

test("detectHits ignores table names outside SQL-looking lines", () => {
  const idx = buildPinnedIndex([
    { file: "flows/observe/x.spec.ts", text: SPEC },
  ]);
  const hits = detectHits(idx, {
    "frontend/src/sections/a/b.jsx": {
      status: "M",
      added: ["const spans = rows;"],
      removed: [],
    },
  });
  assert.deepEqual(hits, []);
});

test("detectHits ignores generated, docs, tooling and tests-only files", () => {
  const idx = buildPinnedIndex([
    { file: "flows/observe/x.spec.ts", text: SPEC },
  ]);
  const hits = detectHits(idx, {
    "e2e/flows/observe/x.spec.ts": {
      status: "M",
      added: [
        '  const p = "/tracer/observation-span/list_spans_observe/";',
        "  page.locator('[col-id=\"trace_name\"]');",
      ],
      removed: [],
    },
    "futureagi/tracer/tests/test_spans.py": {
      status: "M",
      added: [
        '    resp = client.get("/tracer/observation-span/list_spans_observe/")',
      ],
      removed: [],
    },
    ".github/workflows/e2e-ci.yml": {
      status: "M",
      added: ["      run: curl /tracer/observation-span/list_spans_observe/"],
      removed: [],
    },
    "frontend/src/generated/flows.json": {
      status: "M",
      added: ['- `col-id="trace_name"`'],
      removed: [],
    },
  });
  assert.equal(hits.length, 0);
});

test("detectHits does not fire on a lowercase update or on prose", () => {
  const idx = buildPinnedIndex(REAL_SPECS);
  assert.deepEqual(
    detectHits(idx, {
      "futureagi/tracer/views/span.py": {
        status: "M",
        added: ["    def update(self, instance, spans):"],
        removed: [],
      },
    }),
    [],
  );
  assert.deepEqual(
    detectHits(idx, {
      "frontend/src/sections/projects/LLMTracing/x.jsx": {
        status: "M",
        added: ["  // update the traces list after a refetch"],
        removed: [],
      },
    }),
    [],
  );
});

test("detectHits still fires on a real SQL line in a backend view", () => {
  const idx = buildPinnedIndex(REAL_SPECS);
  const hits = detectHits(idx, {
    "futureagi/tracer/views/span.py": {
      status: "M",
      added: ['    q = "SELECT id FROM spans FINAL WHERE project_id = %s"'],
      removed: [],
    },
  });
  assert.ok(hits.length > 0);
  assert.ok(hits.every((h) => h.via.includes("table spans")));
});

test("detectHits requires a whole-token match for segments", () => {
  const idx = buildPinnedIndex(REAL_SPECS);
  assert.deepEqual(
    detectHits(idx, {
      "futureagi/model_hub/views/x.py": {
        status: "M",
        added: ['    url = "/model-hub-v2/list/"'],
        removed: [],
      },
    }),
    [],
  );
  const hits = detectHits(idx, {
    "futureagi/model_hub/urls.py": {
      status: "M",
      added: ['    path("model-hub/custom_models/create/", V)'],
      removed: [],
    },
  });
  assert.ok(hits.some((h) => h.via.includes("model-hub")));
});

test("detectNewSurface fires on routes, urls.py, new views, new pages, collector handlers, migrations+serializer", () => {
  const signals = detectNewSurface(
    {
      "frontend/src/routes/sections/dashboard.jsx": {
        status: "M",
        added: ['      path: "alerts-v2",'],
        removed: [],
      },
      "frontend/src/pages/dashboard/alerts-v2.jsx": {
        status: "A",
        added: ["export default 1"],
        removed: [],
      },
      "futureagi/tracer/urls.py": {
        status: "M",
        added: ['router.register(r"alert-rule", AlertRuleView)'],
        removed: [],
      },
      "futureagi/tracer/views/alert_rule.py": {
        status: "A",
        added: ["class AlertRuleView: pass"],
        removed: [],
      },
      "fi-collector/pkg/server/server.go": {
        status: "M",
        added: ['mux.HandleFunc("/v1/logs", s.h)'],
        removed: [],
      },
      "futureagi/tracer/migrations/0099_alert.py": {
        status: "A",
        added: ["migrations.CreateModel("],
        removed: [],
      },
      "futureagi/tracer/serializers/alert.py": {
        status: "A",
        added: ["class AlertSerializer: pass"],
        removed: [],
      },
    },
    "fix",
    [],
  );
  assert.equal(signals.length, 6);
});

test("Skills has its own catalog prefix and uncovered-feature signal", () => {
  assert.equal(FE_AREA.skills, "skills");
  assert.equal(AREA_OF_E2E_DIR.skills, "SKILLS");
  assert.deepEqual(detectNewSurface({
    "frontend/src/sections/skills/library/SkillsLibraryView.jsx": {
      status: "M", added: ["new behavior"], removed: [],
    },
  }, "feat", ["skills"]), [
    "feat: PR in area skills, which has no flows",
  ]);
});

test("the Insights hub has its own area and a catalog prefix the flow id pattern accepts", () => {
  assert.equal(FE_AREA["insights-hub"], "insights-hub");
  assert.equal(AREA_OF_E2E_DIR["insights-hub"], "INSIGHTSHUB");
  assert.match(`${AREA_OF_E2E_DIR["insights-hub"]}-E2E-001`, /^[A-Z]+-E2E-\d{3}$/);
  assert.deepEqual(
    classifyPath("frontend/src/sections/insights-hub/InsightsHubPage.jsx"),
    { cls: "B2", area: "insights-hub" },
  );
  assert.deepEqual(detectNewSurface({
    "frontend/src/sections/insights-hub/InsightsHubPage.jsx": {
      status: "M", added: ["new behavior"], removed: [],
    },
  }, "feat", ["insights-hub"]), [
    "feat: PR in area insights-hub, which has no flows",
  ]);
});

test("detectNewSurface fires on feat title in an area with no flows", () => {
  const signals = detectNewSurface(
    {
      "frontend/src/sections/alerts/List.jsx": {
        status: "M",
        added: ["x"],
        removed: [],
      },
    },
    "feat",
    ["alerts"],
  );
  assert.deepEqual(signals, ["feat: PR in area alerts, which has no flows"]);
});

test("detectNewSurface ignores added files that classifyPath calls non-surface", () => {
  // Fixtures hardcode `status: "M"`, so only a unit case can carry an added file.
  assert.deepEqual(
    detectNewSurface(
      {
        "frontend/src/pages/dashboard/settings/WorkspaceSettings/__tests__/workspace-general-no-workspace.test.jsx":
          { status: "A", added: ["it('renders', () => {})"], removed: [] },
        "futureagi/agent_playground/tests/views/test_graph.py": {
          status: "A",
          added: ["def test_graph(): pass"],
          removed: [],
        },
      },
      "fix",
      [],
    ),
    [],
  );
  assert.deepEqual(
    detectNewSurface(
      {
        "frontend/src/pages/dashboard/alerts.jsx": {
          status: "A",
          added: ["export default function Alerts() {}"],
          removed: [],
        },
      },
      "fix",
      [],
    ),
    ["new page frontend/src/pages/dashboard/alerts.jsx"],
  );
});

test("detectNewSurface: a bug fix plus its regression test is not NEW-FLOW", () => {
  const r = classifyChange({
    fileDiffs: {
      "frontend/src/sections/projects/LLMTracing/Toolbar.jsx": {
        status: "M",
        added: ["const a = 1;"],
        removed: [],
      },
      "frontend/src/pages/dashboard/settings/WorkspaceSettings/__tests__/x.test.jsx":
        { status: "A", added: ["it('x', () => {})"], removed: [] },
    },
    specs: [],
    flowCatalog: { areas: ["observe"], ids: ["OBS-E2E-001"] },
    titleType: "fix",
    body: null,
  });
  assert.deepEqual(r.newSurfaceSignals, []);
  assert.equal(r.classification, "UNDETERMINED");
});

test("detectNewSurface: migration in one app is not flagged by serializer in another app", () => {
  assert.deepEqual(
    detectNewSurface(
      {
        "futureagi/mcp_server/migrations/0006_mcpconnection_oauth_generation.py":
          {
            status: "A",
            added: ["migrations.AddField(model_name='mcpconnection', name='oauth_generation')"],
            removed: [],
          },
        "futureagi/simulate/serializers/agent_fix.py": {
          status: "M",
          added: ["proposer_model = serializers.CharField()"],
          removed: [],
        },
      },
      "fix",
      [],
    ),
    [],
  );
});

test("detectNewSurface: editing a paths.js value does not fire the key signal", () => {
  const edit = {
    "frontend/src/routes/paths.js": {
      status: "M",
      added: ["    alerts: `${ROOTS.DASHBOARD}/alerts-v2`,"],
      removed: ["    alerts: `${ROOTS.DASHBOARD}/alerts`,"],
    },
  };
  assert.deepEqual(detectNewSurface(edit, "fix", []), []);
  const add = {
    "frontend/src/routes/paths.js": {
      status: "M",
      added: ["    alertsOverview: `${ROOTS.DASHBOARD}/alerts-v2`,"],
      removed: [],
    },
  };
  assert.deepEqual(detectNewSurface(add, "fix", []), [
    "added path key in frontend/src/routes/paths.js",
  ]);
});

test("parseMarker reads each kind and flags problems", () => {
  assert.deepEqual(parseMarker("blah\nE2E: new OBS-E2E-003, OBS-E2E-004\n"), {
    raw: "E2E: new OBS-E2E-003, OBS-E2E-004",
    kind: "new",
    ids: ["OBS-E2E-003", "OBS-E2E-004"],
    reason: null,
    problems: [],
  });
  assert.equal(parseMarker("E2E: exempt (docs)").reason, "docs");
  assert.equal(
    parseMarker("E2E: exempt (harness-gap second user)").reason,
    "harness-gap second user",
  );
  assert.deepEqual(parseMarker("E2E: exempt (because)").problems, [
    "unknown exemption reason: because",
  ]);
  assert.deepEqual(parseMarker("E2E: new obs-e2e-1").problems, [
    "no flow id of the form AREA-E2E-nnn",
  ]);
  assert.equal(parseMarker("E2E:\n"), null);
  assert.equal(parseMarker(null), null);
  assert.deepEqual(
    parseMarker("E2E: new A-E2E-001\nE2E: exempt (docs)").problems,
    ["more than one E2E: line"],
  );
});

test("parseMarker ignores the template's HTML-comment examples", () => {
  const body =
    "## E2E coverage\n\n<!-- One line.\n     E2E: new <ID>  a flow added\n     E2E: exempt (<reason>) -->\n\nE2E: covered-by OBS-E2E-001\n";
  assert.deepEqual(parseMarker(body), {
    raw: "E2E: covered-by OBS-E2E-001",
    kind: "covered-by",
    ids: ["OBS-E2E-001"],
    reason: null,
    problems: [],
  });
  assert.equal(parseMarker("<!-- E2E: new <ID> -->\nE2E:\n"), null);
});

test("parseMarker treats the template's unfilled E2E: line as absent", () => {
  const template = readFileSync(
    new URL("../../.github/PULL_REQUEST_TEMPLATE.md", import.meta.url),
    "utf8",
  );
  assert.equal(parseMarker(template), null);
  assert.equal(
    parseMarker(
      "## E2E coverage\n\nE2E:\n\n---\n\n## 1) What changes were done\n",
    ),
    null,
  );
});

const base = {
  newFlowIds: [],
  changedFlowFiles: {},
  catalogIds: ["OBS-E2E-001", "OBS-E2E-002", "EVAL-E2E-001", "AUTH-E2E-001"],
};

test("decide: EXEMPT passes without marker", () => {
  assert.equal(
    decide({
      ...base,
      classification: "EXEMPT",
      autoReason: "docs",
      hits: [],
      marker: null,
    }).verdict,
    "pass",
  );
});
test("decide: UPDATE-EXISTING needs updated/covered-by", () => {
  const hits = [{ id: "OBS-E2E-001", via: "x" }];
  assert.equal(
    decide({ ...base, classification: "UPDATE-EXISTING", hits, marker: null })
      .verdict,
    "needs-marker",
  );
  assert.equal(
    decide({
      ...base,
      classification: "UPDATE-EXISTING",
      hits,
      marker: parseMarker("E2E: covered-by OBS-E2E-001"),
    }).verdict,
    "pass",
  );
  assert.equal(
    decide({
      ...base,
      classification: "UPDATE-EXISTING",
      hits,
      marker: parseMarker("E2E: updated OBS-E2E-001"),
      changedFlowFiles: {
        "e2e/flows/observe/trace-ingestion.spec.ts": "test('OBS-E2E-001: x'",
      },
    }).verdict,
    "pass",
  );
  assert.equal(
    decide({
      ...base,
      classification: "UPDATE-EXISTING",
      hits,
      marker: parseMarker("E2E: updated OBS-E2E-001"),
    }).verdict,
    "block",
  );
  assert.equal(
    decide({
      ...base,
      classification: "UPDATE-EXISTING",
      hits,
      marker: parseMarker("E2E: covered-by OBS-E2E-009"),
    }).verdict,
    "block",
  );
});
test("decide: NEW-FLOW needs a new flow id under e2e/flows; exempt requires override", () => {
  assert.equal(
    decide({
      ...base,
      classification: "NEW-FLOW",
      hits: [],
      marker: parseMarker("E2E: new ALERT-E2E-001"),
      newFlowIds: ["ALERT-E2E-001"],
    }).verdict,
    "pass",
  );
  assert.equal(
    decide({
      ...base,
      classification: "NEW-FLOW",
      hits: [],
      marker: parseMarker("E2E: new ALERT-E2E-001"),
    }).verdict,
    "block",
  );
  const r = decide({
    ...base,
    classification: "NEW-FLOW",
    hits: [],
    marker: parseMarker("E2E: exempt (refactor)"),
  });
  assert.equal(r.verdict, "block");
  assert.match(r.explanation, /reviewer override/);
  assert.equal(
    decide({ ...base, classification: "NEW-FLOW", hits: [], marker: null })
      .verdict,
    "needs-marker",
  );
});
test("decide: UNDETERMINED passes with any well-formed marker", () => {
  assert.equal(
    decide({
      ...base,
      classification: "UNDETERMINED",
      hits: [],
      marker: parseMarker("E2E: exempt (cosmetic)"),
    }).verdict,
    "pass",
  );
  assert.equal(
    decide({ ...base, classification: "UNDETERMINED", hits: [], marker: null })
      .verdict,
    "needs-marker",
  );
});

test("classifyChange end to end on a docs-only diff", () => {
  const r = classifyChange({
    fileDiffs: { "README.md": { status: "M", added: ["x"], removed: [] } },
    specs: [],
    flowCatalog: { areas: ["observe"], ids: ["OBS-E2E-001"] },
    titleType: "docs",
    body: null,
  });
  assert.equal(r.classification, "EXEMPT");
  assert.equal(r.autoReason, "docs");
  assert.equal(r.verdict, "pass");
});

test("classifyChange reports no-changes on an empty diff", () => {
  const r = classifyChange({
    fileDiffs: {},
    specs: [],
    flowCatalog: { areas: ["observe"], ids: ["OBS-E2E-001"] },
    titleType: null,
    body: null,
  });
  assert.equal(r.classification, "EXEMPT");
  assert.equal(r.autoReason, "no-changes");
  assert.equal(r.verdict, "pass");
});

test("classifyChange still reports generated when every changed file is generated", () => {
  const r = classifyChange({
    fileDiffs: {
      "api_contracts/openapi/swagger.json": {
        status: "M",
        added: ["x"],
        removed: [],
      },
    },
    specs: [],
    flowCatalog: { areas: ["observe"], ids: ["OBS-E2E-001"] },
    titleType: null,
    body: null,
  });
  assert.equal(r.autoReason, "generated");
});

const PROMPT_LIBRARY_DIFF = {
  "futureagi/model_hub/urls.py": {
    status: "M",
    added: [
      '    path("model-hub/prompt-library/", PromptLibraryView.as_view()),',
    ],
    removed: [],
  },
  "frontend/src/sections/prompt/PromptLibrary.jsx": {
    status: "A",
    added: ['const URL = "/model-hub/prompt-library/";'],
    removed: [],
  },
};
const promptLibraryChange = (body) =>
  classifyChange({
    fileDiffs: PROMPT_LIBRARY_DIFF,
    specs: REAL_SPECS,
    flowCatalog: REAL_FLOWS,
    titleType: "feat",
    body,
  });

test("classifyChange: new surface outranks a hit on an existing flow's pinned segment", () => {
  const r = promptLibraryChange(null);
  assert.equal(r.classification, "NEW-FLOW");
  assert.equal(r.verdict, "needs-marker");
  assert.ok(r.hits.some((h) => h.id === "EVAL-E2E-001"));
});

test("classifyChange: covered-by an existing flow does not satisfy NEW-FLOW", () => {
  const r = promptLibraryChange("E2E: covered-by EVAL-E2E-001");
  assert.equal(r.verdict, "block");
  assert.match(r.explanation, /reviewer override/);
});

test("resolveBase prefers --base, then the PR's base branch, then origin/dev", () => {
  assert.equal(
    resolveBase({ base: "origin/main", prBase: "dev" }),
    "origin/main",
  );
  assert.equal(resolveBase({ base: null, prBase: "main" }), "origin/main");
  assert.equal(resolveBase({ base: null, prBase: null }), "origin/dev");
});

test("classifyChange: behaviour file in a covered area with no hits and no signal is UNDETERMINED", () => {
  const r = classifyChange({
    fileDiffs: {
      "frontend/src/sections/projects/LLMTracing/Toolbar.jsx": {
        status: "M",
        added: ["const a = 1;"],
        removed: [],
      },
    },
    specs: [],
    flowCatalog: { areas: ["observe"], ids: ["OBS-E2E-001"] },
    titleType: "fix",
    body: null,
  });
  assert.equal(r.classification, "UNDETERMINED");
  assert.deepEqual(r.areas, ["observe"]);
});

test("parseMarker accepts every reason the tool itself prints", () => {
  for (const reason of [
    "docs",
    "tooling",
    "tests-only",
    "not-in-stack",
    "backend-internal",
    "gateway-internal",
    "cosmetic",
    "refactor",
    "test-support",
    "stack-shape",
    "generated",
    "unclassified",
    "merge-back",
  ])
    assert.deepEqual(
      parseMarker(`E2E: exempt (${reason})`).problems,
      [],
      reason,
    );
});

test("decide: an auto-exempt diff is never blocked on marker grammar", () => {
  assert.equal(
    decide({
      ...base,
      classification: "EXEMPT",
      autoReason: "stack-shape",
      hits: [],
      marker: parseMarker("E2E: exempt (because)"),
    }).verdict,
    "pass",
  );
  // A malformed marker still blocks wherever a declaration is actually owed.
  assert.equal(
    decide({
      ...base,
      classification: "UNDETERMINED",
      hits: [],
      marker: parseMarker("E2E: exempt (because)"),
    }).verdict,
    "block",
  );
});

test("decide: the needs-marker hint lists each flow id once", () => {
  const r = decide({
    ...base,
    classification: "UPDATE-EXISTING",
    hits: [
      { id: "OBS-E2E-001", via: "a.py: spans" },
      { id: "OBS-E2E-001", via: "b.jsx: /dashboard/observe" },
      { id: "harness:mock-llm.spec.ts", via: "c.py: /v1/chat" },
    ],
    marker: null,
  });
  assert.equal(r.verdict, "needs-marker");
  assert.equal(r.explanation.match(/OBS-E2E-001/g).length, 2); // once per suggested line
  assert.doesNotMatch(r.explanation, /harness:/);
});

test("parseDiff keeps content lines that start with -- or ++", () => {
  const status =
    "M\tfutureagi/tracer/views/span.py\nM\tfi-collector/pkg/x.go\n";
  const full = [
    "diff --git a/futureagi/tracer/views/span.py b/futureagi/tracer/views/span.py",
    "index 1111111..2222222 100644",
    "--- a/futureagi/tracer/views/span.py",
    "+++ b/futureagi/tracer/views/span.py",
    "@@ -1,3 +1,3 @@",
    ' q = "SELECT 1"',
    // Content lines that render as `--- ` / `+++ ` once the diff marker is
    // prepended: a removed SQL comment `-- keep …` and an added `++ …` line.
    // These are the only shapes the old unanchored `/^(\\+\\+\\+|---) /` header
    // regex could swallow — a fixture whose lines merely start with `--`/`++`
    // passes on unfixed code and pins nothing.
    "--- keep the projection FROM spans FINAL",
    "+++ counter for spans",
    "diff --git a/fi-collector/pkg/x.go b/fi-collector/pkg/x.go",
    "--- a/fi-collector/pkg/x.go",
    "+++ b/fi-collector/pkg/x.go",
    "@@ -1 +1 @@",
    "-++i",
    "+++i + 1",
    "",
  ].join("\n");
  const d = parseDiff(status, full);
  assert.deepEqual(d["futureagi/tracer/views/span.py"].added, [
    "++ counter for spans",
  ]);
  assert.deepEqual(d["futureagi/tracer/views/span.py"].removed, [
    "-- keep the projection FROM spans FINAL",
  ]);
  assert.deepEqual(d["fi-collector/pkg/x.go"].added, ["++i + 1"]);
  assert.deepEqual(d["fi-collector/pkg/x.go"].removed, ["++i"]);
});

test("parseDiff records rename status from --name-status", () => {
  const d = parseDiff(
    "A\tfrontend/src/pages/dashboard/alerts.jsx\nR100\ta/old.py\ta/new.py\n",
    "",
  );
  assert.equal(d["frontend/src/pages/dashboard/alerts.jsx"].status, "A");
  assert.equal(d["a/new.py"].status, "R");
});

test("parseArgs rejects an unknown flag instead of silently ignoring it", () => {
  assert.deepEqual(parseArgs(["--title", "feat(x): y", "--json"]), {
    base: null,
    head: "HEAD",
    pr: null,
    body: null,
    title: "feat(x): y",
    json: true,
  });
  assert.throws(() => parseArgs(["--titel", "feat(x): y"]), /unknown flag/);
  assert.throws(() => parseArgs(["origin/dev"]), /unknown flag/);
});

test("renderHuman marks pinned hits under a passing EXEMPT as informational", () => {
  const exempt = renderHuman({
    classification: "EXEMPT",
    autoReason: "backend-internal",
    areas: [],
    hits: [{ id: "OBS-E2E-001", via: "spans.py: table spans" }],
    newSurfaceSignals: [],
    areasWithoutFlows: [],
    marker: null,
    verdict: "pass",
    explanation: "exempt (backend-internal); no declaration needed",
  }).join("\n");
  assert.match(exempt, /informational/);
  assert.match(exempt, /OBS-E2E-001/);

  const update = renderHuman({
    classification: "UPDATE-EXISTING",
    autoReason: null,
    areas: ["observe"],
    hits: [{ id: "OBS-E2E-001", via: "spans.py: table spans" }],
    newSurfaceSignals: [],
    areasWithoutFlows: [],
    marker: null,
    verdict: "needs-marker",
    explanation: "…",
  }).join("\n");
  assert.match(update, /flows hit: OBS-E2E-001/);
  assert.doesNotMatch(update, /informational/);
});

test("renderHuman names the behaviour files behind an UNDETERMINED verdict", () => {
  const base = {
    classification: "UNDETERMINED",
    autoReason: null,
    areas: ["observe"],
    hits: [],
    newSurfaceSignals: [],
    areasWithoutFlows: [],
    marker: null,
    verdict: "needs-marker",
    explanation: "behaviour files changed with no recognised signal",
  };
  const file = (path, cls) => ({ path, cls, area: "observe" });

  // "behaviour files changed" is unactionable on a large diff unless the files
  // are named; exempt classes must not be listed as the reason.
  const one = renderHuman({
    ...base,
    files: [
      file("frontend/src/components/traceDetail/SpanDetailPane.jsx", "B2"),
      file("README.md", "E1"),
    ],
  }).join("\n");
  assert.match(
    one,
    /Why: 1 behaviour file — frontend\/src\/components\/traceDetail\/SpanDetailPane\.jsx \(B2\)/,
  );
  assert.doesNotMatch(one, /README\.md/);

  // Long lists are capped so the line stays readable, with the remainder counted.
  const many = renderHuman({
    ...base,
    files: Array.from({ length: 7 }, (_, i) =>
      file(`frontend/src/sections/observe/f${i}.jsx`, "B2"),
    ),
  }).join("\n");
  assert.match(many, /Why: 7 behaviour files —/);
  assert.match(many, /\+2 more/);

  // Only UNDETERMINED needs the explanation; the others already say why.
  const exempt = renderHuman({
    ...base,
    classification: "EXEMPT",
    autoReason: "docs",
    verdict: "pass",
    files: [file("README.md", "E1")],
  }).join("\n");
  assert.doesNotMatch(exempt, /Why:/);
});

for (const n of [2265, 2182, 1976, 2321, 2358, 2300]) {
  test(`fixture PR #${n} classifies as recorded`, async () => {
    const fx = JSON.parse(
      readFileSync(
        new URL(`./fixtures/e2e-coverage/${n}.json`, import.meta.url),
        "utf8",
      ),
    );
    const fileDiffs = Object.fromEntries(
      fx.files.map((f) => [
        f,
        { status: "M", added: fx.addedLines?.[f] ?? [], removed: [] },
      ]),
    );
    const r = classifyChange({
      fileDiffs,
      specs: fx.specs ?? [],
      flowCatalog: fx.flows,
      titleType: fx.titleType,
      body: null,
    });
    assert.equal(r.classification, fx.expected.classification);
    assert.deepEqual(r.areas, fx.expected.areas);
  });
}

test("coverage CLI streams diffs larger than 64 MiB without ENOBUFS and matches surface hits after the 64 MiB mark", (t) => {
  const root = realpathSync(mkdtempSync(path.join(tmpdir(), "e2e-cov-large-")));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const env = {
    ...process.env,
    GIT_AUTHOR_NAME: "Coverage Fixture",
    GIT_AUTHOR_EMAIL: "coverage@example.com",
    GIT_COMMITTER_NAME: "Coverage Fixture",
    GIT_COMMITTER_EMAIL: "coverage@example.com",
  };
  const git = (...args) =>
    execFileSync("git", ["-C", root, ...args], { env, encoding: "utf8" }).trim();
  const write = (rel, content) => {
    const file = path.join(root, rel);
    mkdirSync(path.dirname(file), { recursive: true });
    writeFileSync(file, content);
  };
  git("init", "-q");
  mkdirSync(path.join(root, "e2e/scripts"), { recursive: true });
  copyFileSync(
    new URL("./e2e-coverage.mjs", import.meta.url),
    path.join(root, "e2e/scripts/e2e-coverage.mjs"),
  );
  copyFileSync(
    new URL("./flow-ids.mjs", import.meta.url),
    path.join(root, "e2e/scripts/flow-ids.mjs"),
  );
  write(
    "e2e/flows/observe/large-diff-stream.spec.ts",
    `test('OBS-E2E-991: streamed hit check', { tag: ['@flow'], annotation: flowAnnotation({ id: 'OBS-E2E-991', area: 'observe' }) }, async ({ page }) => {\n` +
      `  const EP = "/tracer/large-diff-stream-probe/";\n` +
      `  await page.goto('/dashboard/observe');\n` +
      `});\n`,
  );
  write(
    "futureagi/tracer/views/large_diff_probe.py",
    `def handler():\n    return "/tracer/initial/"\n`,
  );
  git("add", ".");
  git("commit", "-qm", "baseline");
  const base = git("rev-parse", "HEAD");

  // Emit >66 MiB of unified diff before the surface file so single-shot 64 MiB
  // execFileSync would fail with ENOBUFS, and include the pinned endpoint in
  // the E0 file too (which must be ignored) as well as the B3 file sorted after
  // it (which must be parsed and matched into report.hits).
  const line = `${"a".repeat(127)}\n`;
  write(
    "api_contracts/openapi/swagger.json",
    '"/tracer/large-diff-stream-probe/"\n' + line.repeat(540_000),
  );
  write(
    "futureagi/tracer/views/large_diff_probe.py",
    `def handler():\n    return "/tracer/large-diff-stream-probe/"\n`,
  );
  git("add", ".");
  git("commit", "-qm", "large release diff");

  const body = path.join(root, "pr-body.txt");
  writeFileSync(body, "E2E: covered-by OBS-E2E-991\n");
  const result = spawnSync(
    process.execPath,
    [
      path.join(root, "e2e/scripts/e2e-coverage.mjs"),
      "--base",
      base,
      "--head",
      "HEAD",
      "--title",
      "fix(observe): large diff hit check",
      "--body",
      body,
      "--json",
    ],
    { env, encoding: "utf8" },
  );
  assert.equal(result.stderr, "");
  assert.equal(result.status, 0, result.stdout);
  const report = JSON.parse(result.stdout);
  assert.equal(report.classification, "UPDATE-EXISTING");
  assert.equal(report.verdict, "pass");
  assert.ok(
    report.files.some((f) => f.path === "api_contracts/openapi/swagger.json"),
  );
  assert.ok(
    report.hits.some(
      (h) =>
        h.id === "OBS-E2E-991" &&
        h.via.startsWith("futureagi/tracer/views/large_diff_probe.py:"),
    ),
    `expected surface hit after >64 MiB diff, got ${JSON.stringify(report.hits)}`,
  );
  assert.ok(
    !report.hits.some((h) => h.via.startsWith("api_contracts/")),
    `non-surface E0 file must not produce hits, got ${JSON.stringify(report.hits)}`,
  );
});

test("streaming helpers enforce explicit byte, line, and collected-diff bounds", async (t) => {
  const root = realpathSync(mkdtempSync(path.join(tmpdir(), "e2e-cov-cap-")));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const env = {
    ...process.env,
    GIT_AUTHOR_NAME: "Coverage Fixture",
    GIT_AUTHOR_EMAIL: "coverage@example.com",
    GIT_COMMITTER_NAME: "Coverage Fixture",
    GIT_COMMITTER_EMAIL: "coverage@example.com",
  };
  const git = (...args) =>
    execFileSync("git", ["-C", root, ...args], { env, encoding: "utf8" }).trim();
  git("init", "-q");
  writeFileSync(path.join(root, "a.txt"), "seed\n");
  git("add", ".");
  git("commit", "-qm", "base");
  writeFileSync(path.join(root, "a.txt"), `${"x".repeat(200)}\n${"y".repeat(200)}\n`);
  git("add", ".");
  git("commit", "-qm", "bigger");

  await assert.rejects(
    () => gitText(["diff", "HEAD~1", "HEAD"], { cwd: root, maxBytes: 64 }),
    (err) => err?.code === "EMAXBYTES" && /exceeded 64 bytes/.test(err.message),
  );
  await assert.rejects(
    () => gitLines(["diff", "HEAD~1", "HEAD"], () => {}, { cwd: root, maxBytes: 64 }),
    (err) => err?.code === "EMAXBYTES" && /exceeded 64 bytes/.test(err.message),
  );
  await assert.rejects(
    () =>
      gitLines(["diff", "HEAD~1", "HEAD"], () => {}, {
        cwd: root,
        maxBytes: 4096,
        maxLineBytes: 50,
      }),
    (err) => err?.code === "EMAXLINEBYTES" && /exceeded 50 bytes/.test(err.message),
  );

  const parser = createDiffParser("M\tfutureagi/tracer/views/x.py\n", {
    maxCollectedBytes: 20,
  });
  parser.pushLine("diff --git a/futureagi/tracer/views/x.py b/futureagi/tracer/views/x.py");
  parser.pushLine("@@ -1 +1 @@");
  assert.throws(
    () => parser.pushLine(`+${"z".repeat(25)}`),
    (err) => err?.code === "EMAXCOLLECTEDBYTES" && /exceeded 20 bytes/.test(err.message),
  );
});

const STATEFUL_HARNESS_FILES = [
  "futureagi/simulate/services/hosted_harness.py",
  "futureagi/simulate/services/hosted_harness_conversation.py",
  "futureagi/simulate/services/hosted_harness_gateway.py",
  "futureagi/simulate/services/harness_releases.py",
  "futureagi/simulate/services/harness_build_retry.py",
  "futureagi/simulate/services/harness_build_questions.py",
  "futureagi/simulate/services/harness_cancel.py",
  "futureagi/simulate/services/harness_provider.py",
  "futureagi/simulate/services/harness_failure_attribution.py",
];

test("stateful harness services classify as B3/simulate while sibling services stay E5/simulate", () => {
  for (const p of STATEFUL_HARNESS_FILES) {
    assert.deepEqual(
      classifyPath(p),
      { cls: "B3", area: "simulate" },
      `expected B3/simulate for ${p}`,
    );
  }
  for (const sibling of [
    "futureagi/simulate/services/harness_build_checkpoint.py",
    "futureagi/simulate/services/test_executor.py",
  ]) {
    assert.deepEqual(
      classifyPath(sibling),
      { cls: "E5", area: "simulate" },
      `expected E5/simulate for ${sibling}`,
    );
  }
});

test("stateful harness diff is not auto-exempt and blocks every E2E: exempt reason", () => {
  const fileDiffs = {
    "futureagi/simulate/services/harness_releases.py": {
      status: "M",
      added: ['    raise still_stopping_error("customization", "still stopping")'],
      removed: [],
    },
  };
  const catalogWith123 = {
    ids: [...REAL_FLOWS.ids, "SIM-E2E-123"],
    areas: REAL_FLOWS.areas,
  };

  const noMarker = classifyChange({
    fileDiffs,
    specs: REAL_SPECS,
    flowCatalog: catalogWith123,
    titleType: "fix",
    body: "",
  });
  assert.notEqual(noMarker.classification, "EXEMPT");
  assert.notEqual(noMarker.autoReason, "backend-internal");
  assert.equal(noMarker.verdict, "needs-marker");
  assert.deepEqual(noMarker.areas, ["simulate"]);
  assert.doesNotMatch(noMarker.explanation, /E2E: exempt/);
  assert.match(noMarker.explanation, /SIM-E2E-/);

  for (const exemptBody of [
    "E2E: exempt (backend-internal)",
    "E2E: exempt (refactor)",
    "E2E: exempt (unclassified)",
    "E2E: exempt (tests-only)",
    "E2E: exempt (harness-gap external provider not in stack)",
  ]) {
    const blocked = classifyChange({
      fileDiffs,
      specs: REAL_SPECS,
      flowCatalog: catalogWith123,
      titleType: "fix",
      body: exemptBody,
    });
    assert.equal(blocked.verdict, "block", `expected block for ${exemptBody}`);
    assert.match(blocked.explanation, /stateful harness services/);
  }

  const wrongAreaCovered = classifyChange({
    fileDiffs,
    specs: REAL_SPECS,
    flowCatalog: {
      ids: [...catalogWith123.ids, "AUTH-E2E-026"],
      areas: catalogWith123.areas,
    },
    titleType: "fix",
    body: "E2E: covered-by AUTH-E2E-026",
  });
  assert.equal(wrongAreaCovered.verdict, "block");
  assert.match(wrongAreaCovered.explanation, /simulate flow \(SIM-E2E-/);

  const multiAreaCovered = classifyChange({
    fileDiffs,
    specs: REAL_SPECS,
    flowCatalog: {
      ids: [...catalogWith123.ids, "AUTH-E2E-026"],
      areas: catalogWith123.areas,
    },
    titleType: "fix",
    body: "E2E: covered-by AUTH-E2E-026, SIM-E2E-123",
  });
  assert.equal(multiAreaCovered.verdict, "pass");

  const covered = classifyChange({
    fileDiffs,
    specs: REAL_SPECS,
    flowCatalog: catalogWith123,
    titleType: "fix",
    body: "E2E: covered-by SIM-E2E-123",
  });
  assert.equal(covered.verdict, "pass");

  const addedNew = classifyChange({
    fileDiffs,
    specs: REAL_SPECS,
    flowCatalog: catalogWith123,
    newFlowIds: ["SIM-E2E-123"],
    titleType: "fix",
    body: "E2E: new SIM-E2E-123",
  });
  assert.equal(addedNew.verdict, "pass");

  const updated = classifyChange({
    fileDiffs: {
      ...fileDiffs,
      "e2e/flows/simulate/customize-park-continue-lifecycle.spec.ts": {
        status: "M",
        added: ["SIM-E2E-123"],
        removed: [],
      },
    },
    specs: REAL_SPECS,
    flowCatalog: catalogWith123,
    titleType: "fix",
    body: "E2E: updated SIM-E2E-123",
  });
  assert.equal(updated.verdict, "pass");
});
