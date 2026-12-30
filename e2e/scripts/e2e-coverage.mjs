#!/usr/bin/env node
import { execFileSync, spawn } from "node:child_process";
import { existsSync, readFileSync, readdirSync, realpathSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { flowIdsAndAreas } from "./flow-ids.mjs";

const E2E_DIR = path.dirname(path.dirname(fileURLToPath(import.meta.url)));
const REPO_ROOT = path.dirname(E2E_DIR);

const escapeRe = (s) => s.replace(/[.+^$()|[\]\\]/g, "\\$&");

function matchingBrace(glob, open) {
  let depth = 0;
  for (let i = open; i < glob.length; i++) {
    if (glob[i] === "{") depth++;
    else if (glob[i] === "}" && --depth === 0) return i;
  }
  return glob.length;
}

function splitAlternatives(body) {
  const parts = [];
  let depth = 0;
  let start = 0;
  for (let i = 0; i < body.length; i++) {
    if (body[i] === "{") depth++;
    else if (body[i] === "}") depth--;
    else if (body[i] === "," && depth === 0) {
      parts.push(body.slice(start, i));
      start = i + 1;
    }
  }
  parts.push(body.slice(start));
  return parts;
}

function globToSource(glob) {
  let re = "";
  for (let i = 0; i < glob.length; i++) {
    const c = glob[i];
    if (c === "*" && glob[i + 1] === "*") {
      if (glob[i + 2] === "/") {
        re += "(?:.*/)?";
        i += 2;
      } else {
        re += ".*";
        i += 1;
      }
    } else if (c === "*") re += "[^/]*";
    else if (c === "?") re += "[^/]";
    else if (c === "{") {
      const end = matchingBrace(glob, i);
      re +=
        "(?:" +
        splitAlternatives(glob.slice(i + 1, end))
          .map(globToSource)
          .join("|") +
        ")";
      i = end;
    } else re += escapeRe(c);
  }
  return re;
}

export function globToRegExp(glob) {
  return new RegExp("^" + globToSource(glob) + "$");
}

// frontend/src/sections/<dir> → area; sub-dir overrides win.
export const FE_AREA = {
  auth: "auth",
  "oss-first-run": "auth",
  projects: "observe",
  project: "observe",
  overview: "observe",
  "project-detail": "prototype",
  evals: "evals",
  tasks: "tasks",
  skills: "skills",
  develop: "datasets",
  "develop-detail": "datasets",
  "experiment-detail": "datasets",
  huggingface: "datasets",
  data: "datasets",
  prompt: "prompts",
  "prompt-v2": "prompts",
  workbench: "prompts",
  "workbench-v2": "prompts",
  agents: "agents",
  "agent-playground": "agents",
  "knowledge-base": "knowledge-base",
  annotations: "annotations",
  persona: "simulate",
  scenarios: "simulate",
  test: "simulate",
  "test-detail": "simulate",
  gateway: "gateway",
  error: "error-feed",
  "insights-hub": "insights-hub",
  alerts: "alerts",
  dashboards: "dashboards",
  "falcon-ai": "falcon-ai",
  "get-started": "get-started",
  journey: "get-started",
  settings: "settings",
  account: "settings",
  keys: "settings",
  user: "settings",
  address: "settings",
  model: "settings",
  sync: "settings",
};
const FE_SUBDIR_AREA = {
  "projects/Alerts": "alerts",
  "projects/MonitorsView": "alerts",
  "projects/ChartsView": "dashboards",
};
const FE_COMPONENT_AREA = {
  traceDetail: "observe",
  traceDetailDrawer: "observe",
  "filter-panel": "observe",
  ComplexFilter: "observe",
  AgentGraph: "observe",
  "run-insights": "observe",
  eval: "evals",
  "data-table": "datasets",
  "run-tests": "simulate",
  "agent-definitions": "simulate",
  CallLogsDrawer: "simulate",
  CallLogsDetailDrawer: "simulate",
  ChatDetailDrawerV2: "simulate",
  GraphBuilder: "agents",
  charts: "dashboards",
};
// futureagi/<app> → area; file-level overrides (relative to futureagi/) win.
export const BE_APP_AREA = {
  accounts: "auth",
  saml2_auth: "auth",
  tracer: "observe",
  model_hub: "datasets",
  simulate: "simulate",
  agentcc: "gateway",
  agent_playground: "agents",
  integrations: "settings",
  mcp_server: "settings",
  evaluations: "evals",
  agentic_eval: "evals",
  sdk: "sdk-ingestion",
  ai_tools: "datasets",
};
const BE_FILE_AREA = [
  // Skills lives in model_hub, but is not the dataset surface. Keep these
  // overrides ahead of the app fallback, including versioned Skills modules.
  [/^model_hub\/(models|selectors|serializers|views)\/skills_hub(?:_[a-z0-9]+)?\.py$/, "skills"],
  [/^model_hub\/services\/skills_hub\//, "skills"],
  [/^model_hub\/urls_skills_hub(?:_[a-z0-9]+)?\.py$/, "skills"],
  [/^tracer\/views\/(eval_task|custom_eval_config)\.py$/, "evals"],
  [/^tracer\/services\/eval/, "evals"],
  [/^tracer\/views\/feed\//, "error-feed"],
  [/^tracer\/views\/error_analysis\.py$/, "error-feed"],
  [/^tracer\/views\/monitor\.py$/, "alerts"],
  [/^tracer\/utils\/monitor/, "alerts"],
  [/^tracer\/views\/(dashboard|charts)\.py$/, "dashboards"],
  [
    /^tracer\/services\/trajectdb\/query_builders\/dashboard(?:_base|_view_helpers)?\.py$/,
    "dashboards",
  ],
  [/^tracer\/views\/dataset\.py$/, "datasets"],
  [
    /^model_hub\/views\/(annotation_queues|develop_annotations|scores)\.py$/,
    "annotations",
  ],
  [
    /^model_hub\/views\/(standalone_eval|eval_runner|eval_group|eval_summary_templates|separate_evals|ai_eval_writer|metric)\.py$/,
    "evals",
  ],
  [/^model_hub\/views\/(prompt_|run_prompt)/, "prompts"],
  [/^model_hub\/views\/kb\.py$/, "knowledge-base"],
  [
    /^model_hub\/views\/(custom_model|secrets|tools|tts_voices)\.py$/,
    "settings",
  ],
  [/^accounts\/views\/(workspace|rbac|organization|keys|config)/, "settings"],
  [/^ee\/(prompts|agenthub|agent_opt)\//, "prompts"],
  [/^ee\/experiments\//, "datasets"],
  [/^ee\/(evals|turing)\//, "evals"],
  [/^ee\/falcon_ai\//, "falcon-ai"],
  [/^ee\/(usage|billing|licensing)/, "settings"],
  [/^ee\/voice\//, "simulate"],
  [/^ee\/protect\//, "gateway"],
];
// area → flow-id prefix (mirrors e2e/README.md "<AREA>-E2E-<nnn>").
export const AREA_OF_E2E_DIR = {
  auth: "AUTH",
  observe: "OBS",
  evals: "EVAL",
  tasks: "TASK",
  datasets: "DATA",
  skills: "SKILLS",
  prompts: "PROMPT",
  agents: "AGENT",
  prototype: "PROTO",
  "knowledge-base": "KB",
  annotations: "ANNOT",
  simulate: "SIM",
  gateway: "GW",
  "error-feed": "ERR",
  "insights-hub": "INSIGHTSHUB",
  alerts: "ALERT",
  dashboards: "DASH",
  settings: "SET",
  "get-started": "GST",
  "falcon-ai": "FALCON",
  "sdk-ingestion": "SDK",
};

function areaOf(p) {
  let m = p.match(/^frontend\/src\/sections\/([^/]+)(?:\/([^/]+))?/);
  if (m) return FE_SUBDIR_AREA[`${m[1]}/${m[2]}`] ?? FE_AREA[m[1]] ?? null;
  m = p.match(/^frontend\/src\/components\/([^/]+)/);
  if (m) return FE_COMPONENT_AREA[m[1]] ?? null;
  if (p.startsWith("fi-collector/")) return "observe";
  if (p.startsWith("agentcc-gateway/")) return "gateway";
  m = p.match(/^futureagi\/(.+)$/);
  if (m) {
    for (const [re, area] of BE_FILE_AREA) if (re.test(m[1])) return area;
    const app = m[1].startsWith("ee/") ? null : m[1].split("/")[0];
    return app ? BE_APP_AREA[app] ?? null : null;
  }
  return null;
}

// Ordered; first match wins. Specific behaviour rules sit before the broad exempt rules they would otherwise fall into.
const STATEFUL_HARNESS_GLOB =
  "futureagi/simulate/services/{hosted_harness,hosted_harness_conversation,hosted_harness_gateway,harness_releases,harness_build_retry,harness_build_questions,harness_cancel,harness_provider,harness_failure_attribution}.py";
const STATEFUL_HARNESS_RE = globToRegExp(STATEFUL_HARNESS_GLOB);

const RULES = [
  [
    "E0",
    "{api_contracts/openapi/**,frontend/src/generated/**,frontend/src/api/contracts/*.generated.*,agentcc-gateway/internal/contracts/generated/**,api_contracts/gateway/**,api_contracts/filter_contract.json,**/yarn.lock,**/uv.lock,**/go.sum,**/package-lock.json,futureagi/.test_durations}",
  ],
  [
    "E1",
    "{**/*.md,**/*.mdx,docs/**,.github/assets/**,.github/ISSUE_TEMPLATE/**,LICENSE*,NOTICE}",
  ],
  [
    "B7",
    "{docker-compose*.yml,futureagi/docker-compose*.yml,e2e/stack/**,futureagi/entrypoint.sh}",
  ],
  [
    "E2",
    "{.github/**,.husky/**,.lintstagedrc.cjs,scripts/**,package.json,.gitignore,**/.dockerignore,.gitleaks.toml,release-please-config.json,.release-please-manifest.json,deploy/**,.env.example,**/.env*.example,futureagi/.github/**,futureagi/.pre-commit-config.yaml,futureagi/Makefile,futureagi/bin/**,futureagi/.ci/**,agentcc-gateway/Makefile,agentcc-gateway/scripts/**,agentcc-gateway/config*.example.yaml,bin/install*,bin/uninstall,.vscode/**,.agents/**,.claude/**}",
  ],
  // A test lives in a test *directory*; `test_*.py` on its own is not a test rule. The
  // `futureagi/simulate` test-execution domain is a product concept, and `frontend/src/api/tests/`
  // is a production API module — a bare basename rule exempts both as `tests-only`.
  [
    "E3",
    "{futureagi/**/tests/**,**/__tests__/**,**/*.test.*,frontend/**/*.spec.js,frontend/**/*.spec.jsx,**/*_test.go,**/conftest.py,futureagi/.test_quarantine.json,futureagi/docker-compose.test.yml,futureagi/tfc/settings/test.py,frontend/src/setupTests.js,frontend/src/utils/test-utils.jsx,frontend/src/_mock/**,frontend/scripts/api-journeys/**,frontend/.storybook/**,**/*.stories.*,e2e/**,bin/e2e}",
  ],
  [
    "E4",
    "{futureagi/model_serving/**,futureagi/code-executor/**,Dockerfile.simulation-runner*,futureagi/simulate/temporal/activities/hosted_runner.py,futureagi/simulate/services/hosted_runner.py,scripts/verify-simulation-runner-deployment.sh}",
  ],
  [
    "E5",
    "{**/migrations/__init__.py,futureagi/tfc/settings/**,futureagi/tfc/temporal/common/registry.py,futureagi/tfc/celery.py,futureagi/tfc/logging/**,futureagi/tfc/telemetry/**,futureagi/tfc/deployment_telemetry/**,futureagi/tfc/licensing/**,futureagi/tfc/ee_*.py,futureagi/ee/licensing/**,futureagi/*/management/**,futureagi/**/apps.py,futureagi/**/admin.py,futureagi/*/constants/**,futureagi/*/types/**,futureagi/*/pydantic_schemas/**,futureagi/requirements*.txt,futureagi/pyproject.toml,futureagi/Dockerfile*,Dockerfile*}",
  ],
  [
    "B6",
    "{agentcc-gateway/internal/server/handlers.go,agentcc-gateway/internal/server/server.go,agentcc-gateway/internal/providers/openai/**,agentcc-gateway/internal/providers/registry.go,agentcc-gateway/internal/pipeline/**,agentcc-gateway/internal/plugins/{cache,toolpolicy,otel}/**,agentcc-gateway/internal/routing/**,agentcc-gateway/internal/models/**,agentcc-gateway/internal/streaming/**,agentcc-gateway/internal/config/**}",
  ],
  ["E6", "agentcc-gateway/**"],
  [
    "E7",
    "{frontend/src/theme/**,frontend/src/styles/**,frontend/src/global.css,frontend/src/assets/**,frontend/public/**,frontend/src/locales/**,frontend/src/animations/**,frontend/src/newrelic.jsx,frontend/src/config-global.js,frontend/src/main.jsx,frontend/vite.config.*,frontend/eslint*,frontend/.prettierrc*,frontend/package.json,frontend/Dockerfile,frontend/nginx*,frontend/index.html,frontend/src/TreeView/**,frontend/src/components/animate/**,frontend/src/components/{Accordion,chip,chip-selector,ChipContainer,circular-progress-with-label,custom-breadcrumbs,custom-popover,custom-slider,custom-status-chip,DummyWaveform,empty-content,EmptyLayout,file-thumbnail}/**}",
  ],
  [
    "B1",
    "{frontend/src/routes/**,frontend/src/pages/**,frontend/src/layouts/dashboard/config-navigation.jsx}",
  ],
  ["B2", "frontend/src/**"],
  [
    "B4",
    "{futureagi/*/migrations/*.py,futureagi/ee/*/migrations/*.py,futureagi/tracer/services/trajectdb/schema/**}",
  ],
  [
    "B3",
    "{futureagi/**/urls.py,futureagi/**/views/**,futureagi/**/views.py,futureagi/**/serializers/**,futureagi/**/serializers.py,futureagi/**/contracts.py,futureagi/tfc/routers.py,futureagi/tfc/openapi_urls.py,futureagi/tfc/permissions/**,futureagi/tfc/middleware/**,futureagi/tfc/capabilities/**,futureagi/**/authentication.py,futureagi/**/permissions*.py}",
  ],
  ["B3", STATEFUL_HARNESS_GLOB],
  ["E5", "futureagi/**"],
  ["B5", "fi-collector/**"],
].map(([cls, glob]) => [cls, globToRegExp(glob)]);

// Generated, docs, tooling, tests-only, not-in-stack and cosmetic files carry no area: they never decide coverage.
const AREA_CLASSES = new Set([
  "E5",
  "E6",
  "E9",
  "B1",
  "B2",
  "B3",
  "B4",
  "B5",
  "B6",
  "B7",
]);

export function classifyPath(p) {
  const cls = RULES.find(([, re]) => re.test(p))?.[0] ?? "E9";
  return { cls, area: AREA_CLASSES.has(cls) ? areaOf(p) : null };
}

const FLOW_ID_RE = /\b([A-Z]+-E2E-\d{3}):/;
const STRING_RE = /(["'`])(\/[A-Za-z0-9_\-./{}$:?=&]+)\1/g;
// Case-sensitive on purpose: specs write SQL keywords upper-case; a prose "from the app" must not index "the" as a table.
const SQL_TABLE_RE = /\b(?:FROM|JOIN)\s+([a-z_][a-z0-9_]{3,})/g;
const SELECTOR_RE = /(col-id="[^"]+"|data-filter-[a-z-]+|data-testid="[^"]+")/g;

export function buildPinnedIndex(specs) {
  const out = [];
  const push = (literal, flow, kind) => {
    if (literal.length < 6 && kind !== "table") return;
    if (!out.some((e) => e.literal === literal && e.flow === flow))
      out.push({ literal, flow, kind });
  };
  for (const { file, text } of specs) {
    const flow =
      text.match(FLOW_ID_RE)?.[1] ?? `harness:${path.basename(file)}`;
    for (const m of text.matchAll(STRING_RE)) {
      const raw = m[2].split("?")[0];
      const literal = raw.includes("${")
        ? raw.slice(0, raw.indexOf("${"))
        : raw;
      if (literal.length < 8) continue;
      push(literal, flow, "endpoint");
      for (const seg of literal.split("/").filter(Boolean)) {
        if (seg.length >= 8 && /[_-]/.test(seg) && !seg.includes("${"))
          push(seg, flow, "segment");
      }
    }
    for (const m of text.matchAll(SQL_TABLE_RE)) {
      push(m[1], flow, "table");
      // trajectdb-pg-mirror's copy: product code names the Postgres table.
      if (m[1].startsWith("pg_")) push(m[1].slice(3), flow, "table");
    }
    for (const m of text.matchAll(SELECTOR_RE)) push(m[1], flow, "selector");
  }
  return out;
}

// A changed spec, a backend test or a workflow that mentions an endpoint is not a product-surface change.
const NON_SURFACE_CLASSES = new Set(["E0", "E1", "E2", "E3"]);
const SQLISH_RE = /\b(FROM|JOIN|INSERT INTO|UPDATE|TABLE)\b/;
// A segment counts only as a whole token: `model-hub` must not match inside `model-hub-v2`.
const SEGMENT_RE = (seg) =>
  new RegExp(`(?<![A-Za-z0-9_-])${escapeRe(seg)}(?![A-Za-z0-9_-])`);

export function detectHits(index, fileDiffs) {
  const hits = [];
  const seen = new Set();
  const add = (id, via) => {
    const key = `${id}\0${via}`;
    if (seen.has(key)) return;
    seen.add(key);
    hits.push({ id, via });
  };
  const tableGroups = new Map();
  const textGroups = new Map();
  for (const e of index) {
    if (e.kind === "table") {
      let g = tableGroups.get(e.literal);
      if (!g) {
        g = {
          literal: e.literal,
          re: new RegExp(`\\b${escapeRe(e.literal)}\\b`),
          flows: [],
        };
        tableGroups.set(e.literal, g);
      }
      g.flows.push(e.flow);
    } else {
      const key = `${e.kind}\0${e.literal}`;
      let g = textGroups.get(key);
      if (!g) {
        g = {
          literal: e.literal,
          re: e.kind === "segment" ? SEGMENT_RE(e.literal) : null,
          flows: [],
        };
        textGroups.set(key, g);
      }
      g.flows.push(e.flow);
    }
  }
  const tables = [...tableGroups.values()];
  const texts = [...textGroups.values()];
  for (const [file, d] of Object.entries(fileDiffs)) {
    const { cls } = classifyPath(file);
    if (NON_SURFACE_CLASSES.has(cls)) continue;
    const lines = [...d.added, ...d.removed];
    if (!lines.length) continue;
    const joined = lines.join("\n");
    for (const g of texts) {
      if (!joined.includes(g.literal)) continue;
      if (g.re && !g.re.test(joined)) continue;
      for (const flow of g.flows) add(flow, `${file}: ${g.literal}`);
    }
    if (tables.length && SQLISH_RE.test(joined)) {
      const sqlJoined = lines.filter((l) => SQLISH_RE.test(l)).join("\n");
      for (const g of tables) {
        if (!sqlJoined.includes(g.literal)) continue;
        if (!g.re.test(sqlJoined)) continue;
        for (const flow of g.flows) add(flow, `${file}: table ${g.literal}`);
      }
    }
  }
  return hits;
}

const PATH_KEY_RE = /^\s*([A-Za-z_]+):\s*/;

export function detectNewSurface(fileDiffs, titleType, areasWithoutFlows) {
  const signals = [];
  // Same guard `detectHits` carries: a spec, a unit test or a workflow is not a product surface,
  // whatever its path looks like. Without it an added `pages/**/__tests__/x.test.jsx` reads as a new
  // page, and NEW-FLOW is the one classification that refuses a declared exemption.
  const entries = Object.entries(fileDiffs).filter(
    ([f]) => !NON_SURFACE_CLASSES.has(classifyPath(f).cls),
  );
  const serializerApps = new Set(
    entries
      .map(
        ([f]) =>
          f.match(
            /^futureagi\/(ee\/[^/]+|[^/]+)\/(?:.*\/)?serializers?(?:\/|\.py$)/,
          )?.[1],
      )
      .filter(Boolean),
  );
  for (const [file, d] of entries) {
    if (
      /^frontend\/src\/routes\/sections\/.*\.jsx$/.test(file) &&
      d.added.some((l) => /^\s*path:\s*["'`]/.test(l))
    )
      signals.push(`added route in ${file}`);
    if (file === "frontend/src/routes/paths.js") {
      // An edited value re-adds a key that was also removed; only a genuinely new key is a signal.
      const removed = new Set(
        d.removed.map((l) => l.match(PATH_KEY_RE)?.[1]).filter(Boolean),
      );
      if (
        d.added.some((l) => {
          const k = l.match(PATH_KEY_RE)?.[1];
          return k && !removed.has(k);
        })
      )
        signals.push(`added path key in ${file}`);
    }
    if (d.status === "A" && /^frontend\/src\/pages\//.test(file))
      signals.push(`new page ${file}`);
    if (
      /^futureagi\/.*urls\.py$/.test(file) &&
      d.added.some((l) => /(\bpath\(|re_path\(|\.register\()/.test(l))
    )
      signals.push(`added route in ${file}`);
    if (d.status === "A" && /^futureagi\/.*\/views\//.test(file))
      signals.push(`new views module ${file}`);
    if (
      /^fi-collector\//.test(file) &&
      d.added.some((l) => /HandleFunc\(|\.Handle\(/.test(l))
    )
      signals.push(`new collector handler in ${file}`);
    const migApp = file.match(
      /^futureagi\/(ee\/[^/]+|[^/]+)\/migrations\/\d+_.*\.py$/,
    )?.[1];
    if (
      d.status === "A" &&
      migApp &&
      serializerApps.has(migApp) &&
      d.added.some((l) => /CreateModel\(|AddField\(/.test(l))
    )
      signals.push(`schema change surfaced by a serializer: ${file}`);
  }
  if (titleType === "feat") {
    const areas = new Set(
      entries
        .map(([f]) => classifyPath(f))
        .filter((c) => c.cls.startsWith("B") && c.area)
        .map((c) => c.area),
    );
    for (const a of areas)
      if (areasWithoutFlows.includes(a))
        signals.push(`feat: PR in area ${a}, which has no flows`);
  }
  return signals;
}

// Every word `DOMINANT_REASON` can print, plus the two an author states by hand.
const EXEMPT_REASONS = [
  "docs",
  "tooling",
  "tests-only",
  "not-in-stack",
  "backend-internal",
  "gateway-internal",
  "cosmetic",
  "generated",
  "stack-shape",
  "merge-back",
  "unclassified",
  "refactor",
  "test-support",
];
const ID_RE = /\b[A-Z]+-E2E-\d{3}\b/g;

export function parseMarker(body) {
  if (!body) return null;
  const visible = body.replace(/<!--[\s\S]*?-->/g, "");
  const lines = [...visible.matchAll(/^[^\S\r\n]*E2E:[^\S\r\n]*(.*)$/gim)]
    .map((m) => ({ raw: m[0].trim(), rest: m[1].trim() }))
    .filter((l) => l.rest);
  if (!lines.length) return null;
  const { raw, rest } = lines[0];
  const problems = lines.length > 1 ? ["more than one E2E: line"] : [];
  const kind =
    rest.match(/^(new|updated|covered-by|exempt)\b/i)?.[1]?.toLowerCase() ??
    null;
  const ids = [...rest.matchAll(ID_RE)].map((m) => m[0]);
  let reason = null;
  if (!kind) problems.push(`unrecognised marker: ${raw}`);
  else if (kind === "exempt") {
    reason = rest.match(/\((.+)\)/)?.[1]?.trim() ?? null;
    if (!reason) problems.push("exempt needs a (reason)");
    else if (
      !EXEMPT_REASONS.includes(reason) &&
      !reason.startsWith("harness-gap ")
    )
      problems.push(`unknown exemption reason: ${reason}`);
  } else if (!ids.length) problems.push("no flow id of the form AREA-E2E-nnn");
  return { raw, kind, ids, reason, problems };
}

const DOMINANT_REASON = {
  E1: "docs",
  E2: "tooling",
  E3: "tests-only",
  E4: "not-in-stack",
  E5: "backend-internal",
  E6: "gateway-internal",
  E7: "cosmetic",
  E8: "merge-back",
  E9: "unclassified",
  B7: "stack-shape",
  E0: "generated",
};

export function decide({
  classification,
  autoReason,
  hits,
  marker,
  newFlowIds,
  changedFlowFiles,
  catalogIds,
  statefulHarness = false,
}) {
  const out = (verdict, explanation) => ({
    classification,
    autoReason,
    marker,
    verdict,
    explanation,
  });
  // An auto-exempt diff owes no marker at all, so it is never blocked on one's grammar.
  if (classification === "EXEMPT")
    return out("pass", `exempt (${autoReason}); no declaration needed`);
  if (marker?.problems.length)
    return out("block", `malformed E2E marker: ${marker.problems.join("; ")}`);
  const hitIds = [
    ...new Set(
      hits.map((h) => h.id).filter((id) => !id.startsWith("harness:")),
    ),
  ];
  if (!marker)
    return out(
      "needs-marker",
      needsMarkerHint(classification, hitIds, statefulHarness),
    );
  if (classification === "NEW-FLOW" && marker.kind !== "new")
    return out(
      "block",
      `diff introduces new user-visible surface but declares \`${marker.raw}\` — add a flow and declare \`E2E: new <ID>\`, or reviewer override required`,
    );
  if (statefulHarness && marker.kind === "exempt")
    return out(
      "block",
      `stateful harness services need a simulate flow (exemptions like \`${marker.raw}\` are not allowed): declare \`E2E: new|updated|covered-by SIM-E2E-<nnn>\``,
    );
  if (marker.kind === "exempt") return out("pass", `declared ${marker.raw}`);
  if (
    statefulHarness &&
    !marker.ids.some((id) => /^SIM-E2E-\d{3}$/.test(id))
  )
    return out(
      "block",
      `stateful harness services require a simulate flow (SIM-E2E-<nnn>), but \`${marker.raw}\` names only non-simulate flow(s): ${marker.ids.join(", ")}`,
    );
  if (marker.kind === "new") {
    const missing = marker.ids.filter((id) => !newFlowIds.includes(id));
    return missing.length
      ? out(
          "block",
          `declared new ${missing.join(", ")} but no spec under e2e/flows adds that flow id (compared with the base)`,
        )
      : out("pass", `new ${marker.ids.join(", ")} added under e2e/flows`);
  }
  if (marker.kind === "updated") {
    const missing = marker.ids.filter(
      (id) => !Object.values(changedFlowFiles).some((t) => t.includes(id)),
    );
    return missing.length
      ? out(
          "block",
          `declared updated ${missing.join(", ")} but no changed spec under e2e/flows contains them`,
        )
      : out("pass", `updated ${marker.ids.join(", ")}`);
  }
  const unknown = marker.ids.filter((id) => !catalogIds.includes(id));
  if (unknown.length)
    return out(
      "block",
      `covered-by names flows no spec under e2e/flows declares: ${unknown.join(", ")}`,
    );
  return out(
    "pass",
    `covered by ${marker.ids.join(", ")} (unchanged; CI run is the proof)`,
  );
}

function needsMarkerHint(classification, hitIds, statefulHarness = false) {
  if (classification === "UPDATE-EXISTING")
    return `add \`E2E: updated ${hitIds.join(", ")}\` (spec changed) or \`E2E: covered-by ${hitIds.join(", ")}\` (spec unchanged, CI proves it) to the PR body`;
  if (statefulHarness) {
    if (classification === "NEW-FLOW")
      return "stateful harness services changed with new surface: add a simulate flow and declare `E2E: new SIM-E2E-<nnn>`";
    return "stateful harness services changed: declare `E2E: updated SIM-E2E-<nnn>` or `E2E: covered-by SIM-E2E-<nnn>` (exemptions are not allowed)";
  }
  if (classification === "NEW-FLOW")
    return "add a flow and declare `E2E: new <ID>`, or declare `E2E: exempt (<reason>)` for the reviewer to accept";
  return "behaviour files changed with no recognised signal: declare `E2E: updated|covered-by <ID>` or `E2E: exempt (<reason>)`";
}

// `flowCatalog` is {ids, areas} from flowIdsAndAreas() over the head specs;
// `newFlowIds` are the head ids the base lacked. `changedFlowFiles` (path → full head text of each changed spec) is what the CLI passes; tests pass nothing and the
// added-line text stands in for it.
export function classifyChange({
  fileDiffs,
  specs,
  flowCatalog,
  newFlowIds = [],
  titleType,
  body,
  changedFlowFiles: headSpecs,
}) {
  const files = Object.keys(fileDiffs).map((p) => ({
    path: p,
    ...classifyPath(p),
  }));
  const behaviour = files.filter((f) => /^B[1-6]$/.test(f.cls));
  const areas = [
    ...new Set(behaviour.map((f) => f.area).filter(Boolean)),
  ].sort();
  const { areas: coveredAreas, ids: catalogIds } = flowCatalog;
  const areasWithoutFlows = areas.filter((a) => !coveredAreas.includes(a));
  const index = buildPinnedIndex(specs);
  const hits = detectHits(index, fileDiffs);
  const newSurfaceSignals = detectNewSurface(
    fileDiffs,
    titleType,
    areasWithoutFlows,
  );
  let classification,
    autoReason = null;
  if (!behaviour.length) {
    classification = "EXEMPT";
    const counts = {};
    for (const f of files) counts[f.cls] = (counts[f.cls] ?? 0) + 1;
    const dominant =
      Object.entries(counts)
        .filter(([c]) => c !== "E0")
        .sort((a, b) => b[1] - a[1])[0]?.[0] ?? "E0";
    autoReason = files.length ? DOMINANT_REASON[dominant] : "no-changes";
  } else if (newSurfaceSignals.length) classification = "NEW-FLOW";
  else if (hits.some((h) => !h.id.startsWith("harness:")))
    classification = "UPDATE-EXISTING";
  else classification = "UNDETERMINED";
  const changedFlowFiles =
    headSpecs ??
    Object.fromEntries(
      Object.entries(fileDiffs)
        .filter(([p]) => p.startsWith("e2e/flows/"))
        .map(([p, d]) => [p, d.added.join("\n")]),
    );
  const statefulHarness = files.some((f) => STATEFUL_HARNESS_RE.test(f.path));
  const decision = decide({
    classification,
    autoReason,
    hits,
    marker: parseMarker(body),
    newFlowIds,
    changedFlowFiles,
    catalogIds,
    statefulHarness,
  });
  return {
    files,
    areas,
    areasWithoutFlows,
    hits,
    newSurfaceSignals,
    ...decision,
  };
}

function git(args) {
  return execFileSync("git", args, {
    cwd: REPO_ROOT,
    encoding: "utf8",
    maxBuffer: 64 * 1024 * 1024,
  });
}

const DEFAULT_MAX_TEXT_BYTES = 64 * 1024 * 1024;
const DEFAULT_MAX_STREAM_BYTES = 512 * 1024 * 1024;
const DEFAULT_MAX_LINE_BYTES = 16 * 1024 * 1024;
const DEFAULT_MAX_COLLECTED_BYTES = 128 * 1024 * 1024;

function limitError(code, message) {
  const err = new Error(message);
  err.code = code;
  return err;
}

function gitStream(
  args,
  onChunk,
  { cwd = REPO_ROOT, maxBytes = DEFAULT_MAX_STREAM_BYTES } = {},
) {
  return new Promise((resolve, reject) => {
    const child = spawn("git", args, {
      cwd,
      stdio: ["ignore", "pipe", "pipe"],
    });
    let stderr = "";
    let totalBytes = 0;
    let settled = false;
    const fail = (err) => {
      if (settled) return;
      settled = true;
      reject(err);
    };
    child.stdout.setEncoding("utf8");
    child.stderr.setEncoding("utf8");
    child.stdout.on("data", (chunk) => {
      if (settled) return;
      totalBytes += Buffer.byteLength(chunk, "utf8");
      if (totalBytes > maxBytes) {
        child.kill();
        fail(
          limitError(
            "EMAXBYTES",
            `git ${args[0] ?? ""} output exceeded ${maxBytes} bytes`,
          ),
        );
        return;
      }
      try {
        onChunk(chunk);
      } catch (err) {
        child.kill();
        fail(err);
      }
    });
    child.stderr.on("data", (chunk) => {
      if (stderr.length < 64 * 1024) stderr += chunk;
    });
    child.on("error", fail);
    child.on("close", (code, signal) => {
      if (settled) return;
      settled = true;
      if (code === 0) {
        resolve();
        return;
      }
      const err = new Error(
        `git ${args[0] ?? ""} failed (code=${code}, signal=${signal})${stderr ? `: ${stderr.trim()}` : ""}`,
      );
      err.status = code;
      err.signal = signal;
      err.stderr = stderr;
      reject(err);
    });
  });
}

export async function gitText(
  args,
  { cwd = REPO_ROOT, maxBytes = DEFAULT_MAX_TEXT_BYTES } = {},
) {
  const chunks = [];
  await gitStream(args, (chunk) => chunks.push(chunk), { cwd, maxBytes });
  return chunks.join("");
}

export async function gitLines(
  args,
  onLine,
  {
    cwd = REPO_ROOT,
    maxBytes = DEFAULT_MAX_STREAM_BYTES,
    maxLineBytes = DEFAULT_MAX_LINE_BYTES,
  } = {},
) {
  let remainder = "";
  const checkLineLength = (line) => {
    if (Buffer.byteLength(line, "utf8") > maxLineBytes) {
      throw limitError(
        "EMAXLINEBYTES",
        `git ${args[0] ?? ""} line exceeded ${maxLineBytes} bytes`,
      );
    }
  };
  await gitStream(
    args,
    (chunk) => {
      if (!chunk.includes("\n")) {
        remainder += chunk;
        checkLineLength(remainder);
        return;
      }
      const parts = (remainder + chunk).split("\n");
      remainder = parts.pop();
      for (const line of parts) {
        checkLineLength(line);
        onLine(line);
      }
      checkLineLength(remainder);
    },
    { cwd, maxBytes },
  );
  if (remainder) {
    checkLineLength(remainder);
    onLine(remainder);
  }
}

const VALUE_FLAGS = ["base", "head", "pr", "body", "title"];

export function parseArgs(argv) {
  const a = {
    base: null,
    head: "HEAD",
    pr: null,
    body: null,
    title: null,
    json: false,
  };
  for (let i = 0; i < argv.length; i++) {
    const k = argv[i];
    if (k === "--json") a.json = true;
    else if (k.startsWith("--") && VALUE_FLAGS.includes(k.slice(2)))
      a[k.slice(2)] = argv[++i];
    else
      throw new Error(
        `unknown flag: ${k} — expected --json or ${VALUE_FLAGS.map((f) => `--${f}`).join(", ")}`,
      );
  }
  return a;
}

export function resolveBase({ base, prBase }) {
  if (base) return base;
  if (prBase) return `origin/${prBase}`;
  return "origin/dev";
}

export function createDiffParser(
  nameStatus,
  {
    collectLines = () => true,
    maxCollectedBytes = DEFAULT_MAX_COLLECTED_BYTES,
  } = {},
) {
  const fileDiffs = {};
  for (const line of nameStatus.trim().split("\n").filter(Boolean)) {
    const [code, ...paths] = line.split("\t");
    fileDiffs[paths[paths.length - 1]] = {
      status: code[0],
      added: [],
      removed: [],
    };
  }
  // `--- a/x` and `+++ b/x` only mean "header" between `diff --git` and the first `@@`; further
  // down they are content, and a Python `-- note` or a C-ish `++i` line must reach the hit scan.
  let current = null;
  let collectCurrent = false;
  let inHeader = false;
  let collectedBytes = 0;
  return {
    fileDiffs,
    pushLine(line) {
      const m = line.match(/^diff --git a\/(.+?) b\/(.+)$/);
      if (m) {
        const file = m[2];
        current =
          fileDiffs[file] ??
          (fileDiffs[file] = { status: "M", added: [], removed: [] });
        collectCurrent = collectLines(file);
        inHeader = true;
        return;
      }
      if (!current || !collectCurrent) return;
      if (line.startsWith("@@")) inHeader = false;
      else if (!inHeader) {
        if (line.startsWith("+") || line.startsWith("-")) {
          const content = line.slice(1);
          collectedBytes += Buffer.byteLength(content, "utf8");
          if (collectedBytes > maxCollectedBytes) {
            throw limitError(
              "EMAXCOLLECTEDBYTES",
              `collected diff exceeded ${maxCollectedBytes} bytes`,
            );
          }
          if (line.startsWith("+")) current.added.push(content);
          else current.removed.push(content);
        }
      }
    },
  };
}

export function parseDiff(nameStatus, full) {
  const parser = createDiffParser(nameStatus);
  for (const line of full.split("\n")) parser.pushLine(line);
  return parser.fileDiffs;
}

async function readFileDiffs(base, head) {
  // Rules, catalog and spec paths are relative to the application root above.
  // When the app is nested below the git root (e.g. under core/), report both
  // streams relative to it, or user-visible changes fall through to E9.
  // Stream the unified diff line-by-line so release-sized PR diffs never hit
  // execFileSync's maxBuffer (ENOBUFS), and skip line buffering for non-surface
  // classes (E0-E3) whose diff bodies are never consulted.
  const nameStatus = await gitText([
    "diff",
    "--relative",
    "--name-status",
    "-M",
    `${base}...${head}`,
  ]);
  const parser = createDiffParser(nameStatus, {
    collectLines: (file) => !NON_SURFACE_CLASSES.has(classifyPath(file).cls),
  });
  await gitLines(
    ["diff", "--relative", "--unified=0", `${base}...${head}`],
    (line) => parser.pushLine(line),
  );
  return parser.fileDiffs;
}

// Flow ids and areas in the specs at a commit, from the same literals the
// head reading uses. `git grep` exits 1 when nothing matches.
function flowIdsAt(ref) {
  try {
    const lines = git([
      "grep",
      "-h",
      "-E",
      "['\"][A-Z]+-E2E-[0-9]{3}['\"]|area:",
      ref,
      "--",
      ":(glob)e2e/flows/**/*.spec.ts",
    ]);
    return flowIdsAndAreas([lines]);
  } catch (err) {
    if (err.status === 1) return flowIdsAndAreas([]);
    throw err;
  }
}

function readSpecs() {
  const out = [];
  for (const dir of ["flows", "harness"]) {
    const root = path.join(E2E_DIR, dir);
    if (!existsSync(root)) continue;
    const walk = (d) => {
      for (const ent of readdirSync(d, { withFileTypes: true })) {
        const p = path.join(d, ent.name);
        if (ent.isDirectory()) walk(p);
        else if (ent.name.endsWith(".spec.ts"))
          out.push({
            file: path.relative(E2E_DIR, p),
            text: readFileSync(p, "utf8"),
          });
      }
    };
    walk(root);
  }
  return out;
}

export function renderHuman(result) {
  const flowIds = [
    ...new Set(
      result.hits.map((h) => h.id).filter((id) => !id.startsWith("harness:")),
    ),
  ];
  const hitText = result.hits.length
    ? result.hits.map((h) => `${h.id} (${h.via})`).join("; ")
    : "none";
  // Hits are computed for exempt diffs too, and an EXEMPT verdict never consults them. Say so,
  // rather than printing a flow list beside `pass` and leaving the reader to reconcile the two.
  const hitLabel =
    result.classification === "NEW-FLOW"
      ? `also update: ${flowIds.join(", ") || "none"}`
      : result.classification === "EXEMPT" && result.hits.length
        ? `flows hit (informational — an exempt diff owes no declaration; read the diff yourself): ${hitText}`
        : `flows hit: ${hitText}`;
  const lines = [
    `E2E coverage: ${result.classification}${result.autoReason ? ` (${result.autoReason})` : ""} — areas: ${result.areas.join(", ") || "none"} — ${hitLabel}`,
  ];
  if (result.newSurfaceSignals.length)
    lines.push(`New surface: ${result.newSurfaceSignals.join("; ")}`);
  if (result.areasWithoutFlows.length)
    lines.push(
      `Areas with no flows yet: ${result.areasWithoutFlows.join(", ")}`,
    );
  // UNDETERMINED is the commonest verdict, and on its own it only says "behaviour
  // files changed" — on a large diff that leaves the author guessing which ones.
  // Name them, so the answer to "why is this asking me?" is on screen.
  if (result.classification === "UNDETERMINED") {
    const behaviour = result.files.filter((f) => /^B[1-6]$/.test(f.cls));
    const shown = behaviour.slice(0, 5).map((f) => `${f.path} (${f.cls})`);
    const rest = behaviour.length - shown.length;
    lines.push(
      `Why: ${behaviour.length} behaviour file${behaviour.length === 1 ? "" : "s"} — ${shown.join(", ")}${rest > 0 ? `, +${rest} more` : ""}`,
    );
  }
  lines.push(`Marker: ${result.marker ? result.marker.raw : "missing"}`);
  lines.push(`Verdict: ${result.verdict} — ${result.explanation}`);
  return lines;
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  let body = args.body ? readFileSync(args.body, "utf8") : null;
  let title = args.title;
  let prBase = null;
  if (args.pr) {
    const pr = JSON.parse(
      execFileSync(
        "gh",
        ["pr", "view", String(args.pr), "--json", "body,title,baseRefName"],
        { cwd: REPO_ROOT, encoding: "utf8" },
      ),
    );
    body ??= pr.body;
    title ??= pr.title;
    prBase = pr.baseRefName;
  }
  args.base = resolveBase({ base: args.base, prBase });
  const titleType =
    title?.match(
      /^(feat|fix|chore|docs|refactor|test|perf|ci|revert)(\(|:|!)/,
    )?.[1] ?? null;
  const fileDiffs = await readFileDiffs(args.base, args.head);
  // Read at --head, not the working tree: a flow on disk but not committed at
  // the head must not prove `E2E: new`.
  const flowCatalog = flowIdsAt(args.head);
  const baseIds = flowIdsAt(
    git(["merge-base", args.base, args.head]).trim(),
  ).ids;
  const newFlowIds = flowCatalog.ids.filter((id) => !baseIds.includes(id));
  const changedFlowFiles = Object.fromEntries(
    Object.keys(fileDiffs)
      .filter(
        (p) =>
          p.startsWith("e2e/flows/") && existsSync(path.join(REPO_ROOT, p)),
      )
      .map((p) => [p, readFileSync(path.join(REPO_ROOT, p), "utf8")]),
  );
  const result = classifyChange({
    fileDiffs,
    specs: readSpecs(),
    flowCatalog,
    newFlowIds,
    titleType,
    body,
    changedFlowFiles,
  });
  const commits = await gitText([
    "log",
    `${args.base}..${args.head}`,
    "--format=%s%n%b",
  ]);
  const branch = git(["rev-parse", "--abbrev-ref", args.head]).trim();
  result.tickets = [
    ...new Set(
      [
        ...`${branch}\n${commits}\n${title ?? ""}\n${body ?? ""}`.matchAll(
          /\bTH-?(\d{3,5})\b/gi,
        ),
      ].map((m) => `TH-${m[1]}`),
    ),
  ];
  result.base = args.base;
  result.head = args.head;
  result.branch = branch;
  if (args.json) console.log(JSON.stringify(result, null, 2));
  else for (const line of renderHuman(result)) console.log(line);
  process.exit(result.verdict === "pass" ? 0 : 1);
}

if (
  process.argv[1] &&
  realpathSync(process.argv[1]) === realpathSync(fileURLToPath(import.meta.url))
) {
  try {
    await main();
  } catch (err) {
    if (!/^unknown flag: /.test(err?.message)) throw err;
    console.error(err.message);
    process.exit(2);
  }
}
