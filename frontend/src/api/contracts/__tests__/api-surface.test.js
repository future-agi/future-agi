import { describe, expect, it } from "vitest";

import {
  API_SURFACE_CONTRACT,
  API_SURFACE_PATHS,
} from "../api-surface.generated";
import {
  apiPath,
  getContractedApiMethods,
  isContractedApiPath,
  isApiContractExceptionPath,
  uncontractedApiPath,
} from "../api-surface";
import { API_CONTRACT_EXCEPTIONS } from "../api-contract-exceptions";

describe("api surface contract", () => {
  it("generates annotation and model-hub endpoint coverage from Swagger", () => {
    expect(API_SURFACE_CONTRACT.swaggerVersion).toBe("2.0");
    expect(API_SURFACE_CONTRACT.groups["model-hub"]).toHaveProperty(
      "/model-hub/annotation-tasks/",
    );
    expect(API_SURFACE_CONTRACT.groups["model-hub"]).toHaveProperty(
      "/model-hub/annotation-queues/{queue_id}/items/{id}/annotations/submit/",
    );
    expect(API_SURFACE_CONTRACT.groups["model-hub"]).toHaveProperty(
      "/model-hub/annotation-queues/{queue_id}/items/{id}/discussion/{thread_id}/resolve/",
    );
    expect(API_SURFACE_CONTRACT.groups["model-hub"]).toHaveProperty(
      "/model-hub/scores/bulk/",
    );
    expect(API_SURFACE_CONTRACT.groups["model-hub"]).toHaveProperty(
      "/model-hub/dataset/{dataset_id}/annotation-summary/",
    );
    expect(API_SURFACE_CONTRACT.groups.tracer).toHaveProperty(
      "/tracer/project-version/add_annotations/",
    );
  });

  it("generates tracer, filter, and observe endpoint coverage from Swagger", () => {
    expect(API_SURFACE_CONTRACT.groups.tracer).toHaveProperty(
      "/tracer/trace/list_traces/",
    );
    expect(API_SURFACE_CONTRACT.groups.tracer).toHaveProperty(
      "/tracer/observation-span/list_spans/",
    );
    expect(API_SURFACE_CONTRACT.groups.tracer).toHaveProperty(
      "/tracer/trace-session/list_sessions/",
    );
    expect(API_SURFACE_CONTRACT.groups.tracer).toHaveProperty(
      "/tracer/trace/list_voice_calls/",
    );
    expect(API_SURFACE_CONTRACT.groups.tracer).toHaveProperty("/tracer/users/");
    expect(API_SURFACE_CONTRACT.groups.tracer).toHaveProperty(
      "/tracer/observation-span/root-spans/",
    );
    expect(API_SURFACE_CONTRACT.groups.tracer).toHaveProperty(
      "/tracer/observation-span/get_evaluation_details/",
    );
    expect(API_SURFACE_CONTRACT.groups.tracer).toHaveProperty(
      "/tracer/trace/{id}/tags/",
    );
    expect(API_SURFACE_CONTRACT.groups.tracer).toHaveProperty(
      "/tracer/dashboard/{dashboard_pk}/widgets/{id}/query/",
    );
  });

  it("builds only registered paths and preserves method metadata", () => {
    expect(
      apiPath(
        "/model-hub/annotation-queues/{queue_id}/items/{id}/annotate-detail/",
        { queue_id: "queue one", id: "item/1" },
      ),
    ).toBe(
      "/model-hub/annotation-queues/queue%20one/items/item%2F1/annotate-detail/",
    );
    expect(
      getContractedApiMethods("/model-hub/annotation-queues/{id}/"),
    ).toEqual(["delete", "get", "patch", "put"]);
    expect(getContractedApiMethods("/model-hub/annotation-tasks/")).toEqual([
      "get",
    ]);
    expect(getContractedApiMethods("/tracer/trace/{id}/tags/")).toEqual([
      "patch",
    ]);
    expect(getContractedApiMethods("/usage/v2/add-addon/")).toEqual([
      "delete",
      "post",
      "put",
    ]);
    expect(getContractedApiMethods("/usage/v2/usage-overview/")).toEqual([
      "get",
    ]);
    expect(
      apiPath("/usage/v2/invoices/{invoice_id}/", { invoice_id: "invoice/1" }),
    ).toBe("/usage/v2/invoices/invoice%2F1/");
    expect(getContractedApiMethods("/v1/internal/licenses")).toEqual(["post"]);
    expect(getContractedApiMethods("/falcon-ai/conversations/")).toEqual([
      "get",
      "post",
    ]);
    expect(isContractedApiPath("/not-in-openapi/")).toBe(false);
    expect(() => apiPath("/not-in-openapi/")).toThrow(
      "API path is not in generated contract",
    );
    expect(() => apiPath("/tracer/trace/{id}/tags/")).toThrow(
      'Missing API path param "id"',
    );
  });

  it("checks every exception exactly once and bounds the entire agentcc group", () => {
    const entries = Object.entries(API_CONTRACT_EXCEPTIONS);
    const gateway = entries.filter(([, meta]) =>
      meta.reason.includes("Gateway console"),
    );
    const credits = entries.filter(([path]) =>
      path.startsWith("/agentcc/managed-credits/"),
    );
    const dsx = entries.filter(
      ([, meta]) => meta.reason === "dsx prototype (PRODUCT-SPEC §6.2)",
    );
    const bulkExports = entries.filter(([, meta]) => meta.group === "tracer");
    // The export and export-schedule routes are in the Swagger surface now
    // (warehouse export r3); the only tracer exceptions left are the two
    // per-project OTLP forwarding routes. The two run summary routes are in
    // Swagger (published with the run summary API), so they are contracted and
    // no longer listed as exceptions.
    expect(bulkExports.map(([path]) => path).sort()).toEqual([
      "/tracer/project/{project_id}/otlp-forwarding/",
      "/tracer/project/{project_id}/otlp-forwarding/test/",
    ]);
    const projectAutomation = entries.filter(
      ([path, meta]) =>
        meta.group === "model-hub" &&
        path.startsWith("/model-hub/projects/") &&
        path.includes("/automation-rules/"),
    );
    expect(projectAutomation.map(([path]) => path).sort()).toEqual([
      "/model-hub/projects/{project_id}/automation-rules/",
      "/model-hub/projects/{project_id}/automation-rules/{id}/",
      "/model-hub/projects/{project_id}/automation-rules/{id}/evaluate/",
    ]);
    const checked = [
      ...gateway,
      ...credits,
      ...dsx,
      ...bulkExports,
      ...projectAutomation,
    ].map(([path]) => path);
    expect(checked.sort()).toEqual(Object.keys(API_CONTRACT_EXCEPTIONS).sort());
    expect(new Set(checked).size).toBe(checked.length);
    expect(
      entries.filter(([, meta]) => meta.group === "agentcc").length,
    ).toBeLessThanOrEqual(35);
    for (const [path] of entries) expect(isContractedApiPath(path)).toBe(false);
    expect(credits.map(([path]) => path)).toEqual([
      "/agentcc/managed-credits/reconciliation/",
    ]);
  });

  it.each([
    ["/tracer/export-schedules/", ["post"]],
    ["/tracer/export-schedules/test-connection/", ["post"]],
    ["/tracer/bulk-exports/", ["post"]],
    ["/tracer/bulk-exports/{job_id}/", ["get"]],
  ])("contracts the export route %s", (template, methods) => {
    expect(API_CONTRACT_EXCEPTIONS[template]).toBeUndefined();
    expect(isContractedApiPath(template)).toBe(true);
    methods.forEach((method) =>
      expect(getContractedApiMethods(template)).toContain(method),
    );
  });

  it("lets only pending gateway console endpoints bypass the contract", () => {
    expect(
      API_CONTRACT_EXCEPTIONS["/agentcc/managed-credits/reconciliation/"],
    ).toMatchObject({
      group: "agentcc",
      status: "active_uncontracted",
      next: expect.stringContaining("apiPath()"),
    });
    const exceptions = Object.entries(API_CONTRACT_EXCEPTIONS).filter(
      ([, meta]) => meta.reason.includes("Gateway console"),
    );
    expect(
      Object.values(API_CONTRACT_EXCEPTIONS).filter(
        (meta) => meta.group === "agentcc",
      ).length,
    ).toBeLessThanOrEqual(35);
    for (const [template, meta] of exceptions) {
      expect(template).toMatch(/^\/agentcc\//);
      expect(isContractedApiPath(template)).toBe(false);
      expect(meta).toEqual({
        group: "agentcc",
        status: "active_uncontracted",
        reason: expect.stringContaining("Gateway console"),
        next: expect.stringContaining("apiPath()"),
      });
    }
  });

  it.each([
    ["/model-hub/datasets/query/", ["get"]],
    ["/model-hub/datasets/{dataset_id}/rows/{row_id}/", ["get"]],
    ["/model-hub/experiment-runs/{run_id}/evaluate/", ["post"]],
    ["/model-hub/datasets/{dataset_id}/runs/", ["get"]],
    ["/model-hub/datasets/{dataset_id}/results/", ["get"]],
    ["/model-hub/datasets/{dataset_id}/results/analysis/", ["get"]],
    ["/model-hub/datasets/{dataset_id}/result-columns/", ["get", "put"]],
    ["/model-hub/datasets/{dataset_id}/result-columns/values/", ["get"]],
    ["/model-hub/datasets/{dataset_id}/versions/", ["get", "post"]],
    [
      "/model-hub/datasets/{dataset_id}/versions/{version_id}/",
      ["get", "patch"],
    ],
    ["/model-hub/datasets/{dataset_id}/versions/{version_id}/table/", ["get"]],
    ["/model-hub/audit/", ["get"]],
    [
      "/model-hub/eval-templates/{template_id}/versions/{version}/preview/",
      ["get"],
    ],
    [
      "/model-hub/datasets/{dataset_id}/versions/{version_id}/changes/",
      ["get"],
    ],
    [
      "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/record/",
      ["post"],
    ],
    ["/model-hub/datasets/{dataset_id}/baseline/", ["delete", "get", "put"]],
    ["/model-hub/datasets/{dataset_id}/assignments/", ["get", "post"]],
    ["/model-hub/datasets/{dataset_id}/access/", ["get", "post", "put"]],
    ["/model-hub/workspaces/{workspace_id}/sharing-policy/", ["get", "put"]],
    [
      "/model-hub/datasets/{dataset_id}/assignments/{assignment_id}/",
      ["patch"],
    ],
    ["/model-hub/datasets/{dataset_id}/best-of/", ["get", "post"]],
    ["/model-hub/datasets/{dataset_id}/classification/", ["get", "put"]],
    ["/model-hub/datasets/{dataset_id}/task-compare/", ["get"]],
    ["/model-hub/datasets/{dataset_id}/task-compare/review/", ["get", "post"]],
    ["/model-hub/develops/{dataset_id}/add_expression_column/", ["post"]],
    ["/model-hub/leaderboards/", ["get", "post"]],
    ["/model-hub/leaderboards/{leaderboard_id}/", ["delete", "get", "patch"]],
    ["/model-hub/results/match/", ["get"]],
    ["/model-hub/datasets/{dataset_id}/comments/", ["get"]],
    ["/model-hub/datasets/{dataset_id}/derived-metrics/", ["get", "put"]],
    [
      "/model-hub/datasets/{dataset_id}/rows/{row_id}/comments/",
      ["get", "post"],
    ],
    [
      "/model-hub/datasets/{dataset_id}/rows/{row_id}/comments/{comment_id}/",
      ["delete", "patch"],
    ],
    ["/model-hub/datasets/{dataset_id}/translate/", ["get", "post"]],
    ["/model-hub/r4/datasets/{dataset_id}/voice-summary/", ["get"]],
    ["/model-hub/r4/runs/{run_id}/paths/", ["get"]],
    ["/agentcc/managed-credits/", ["get"]],
    ["/agentcc/managed-credits/entries/", ["get"]],
    ["/agentcc/managed-credits/statement/", ["get"]],
    ["/agentcc/managed-credits/checkout/", ["post"]],
    ["/agentcc/managed-credits/checkout/{session_id}/", ["get"]],
    ["/agentcc/managed-credits/settings/", ["get", "put"]],
    ["/agentcc/managed-credits/grant/", ["post"]],
    ["/agentcc/managed-credits/adjust/", ["post"]],
    ["/agentcc/managed-credits/refund/", ["post"]],
    // The workspace's decision-model listing is served and documented.
    ["/agentcc/decisions/models/", ["get"]],
  ])(
    "requires the published contract for %s instead of an exception",
    (path, methods) => {
      expect(isContractedApiPath(path)).toBe(true);
      expect(getContractedApiMethods(path)).toEqual(methods);
      expect(isApiContractExceptionPath(path)).toBe(false);
      expect(() => uncontractedApiPath(path)).toThrow(
        "API contract exception path is not registered",
      );
    },
  );

  it("keeps the endpoint registry fully backed by generated contracts", () => {
    // Keep the remaining Datasets + Experiments prototype exceptions exact.
    // Published collaboration, analysis, voice and path routes are checked
    // as contracted above; none of the exceptions below is generated.
    const prototypePaths = Object.entries(API_CONTRACT_EXCEPTIONS)
      .filter(
        ([, meta]) => meta.reason === "dsx prototype (PRODUCT-SPEC \u00a76.2)",
      )
      .map(([template]) => template);
    expect(prototypePaths.sort()).toEqual(
      [
        // shared-edit(F06): resume is contracted now; see the run-control test.
        "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/results/",
        // R4 (implementation; CONTRACT.md "Round 4").
        "/model-hub/r4/run-sources/catalog/",
        "/model-hub/r4/calls/{call_id}/",
        "/model-hub/r4/calls/{call_id}/audio/{channel}",
        "/model-hub/r4/connect/machines/{machine_id}/",
        "/model-hub/r4/connect/tokens/",
        "/model-hub/r4/connect/sessions/{token}/",
        "/model-hub/r4/connect/sessions/{token}/simulate/",
        "/model-hub/r4/connect/agents/{agent_id}/try/",
        "/model-hub/r4/runs/{run_id}/simulate-upload/",
        "/model-hub/r4/runs/{run_id}/rerun/",
        // + the interface contract: 12 paths (the interface contract §3.1 the interface contract; CONTRACT.md "the interface contract").
        "/model-hub/experiments/v2/{experiment_id}/runs/{run_id}/traces/",
        // + the interface contract: 12 paths (the interface contract §3.1 the interface contract; CONTRACT.md "the interface contract").
        // shared-edit(F69): Agreement is covered by the generated contract.
        "/model-hub/eval-templates/{template_id}/improve/",
        "/model-hub/eval-templates/create-remote/",
        "/model-hub/eval-templates/{template_id}/remote/",
        "/model-hub/eval-templates/remote/test/",
        "/model-hub/eval-templates/{template_id}/remote/score-run/",
        "/model-hub/eval-templates/remote/jobs/{job_id}/",
      ].sort(),
    );
    prototypePaths.forEach((template) =>
      expect(isContractedApiPath(template)).toBe(false),
    );
    // Keep the former prototype scenarios in this same exhaustive check.
    // f2c4e6b0c9 (708J REGEN-REGISTRY-01) moved both R3 saved-view routes
    // into the generated contract; they are not prototype exceptions.
    // W96B: the three Results GETs are contracted, but remain launch-held.
    for (const [template, methods] of [
      ["/model-hub/datasets/{dataset_id}/runs/", ["get"]],
      ["/model-hub/datasets/{dataset_id}/results/", ["get"]],
      ["/model-hub/datasets/{dataset_id}/results/analysis/", ["get"]],
      ["/model-hub/datasets/{dataset_id}/versions/", ["get", "post"]],
      [
        "/model-hub/datasets/{dataset_id}/versions/{version_id}/",
        ["get", "patch"],
      ],
      [
        "/model-hub/datasets/{dataset_id}/versions/{version_id}/table/",
        ["get"],
      ],
      ["/model-hub/audit/", ["get"]],
      [
        "/model-hub/eval-templates/{template_id}/versions/{version}/preview/",
        ["get"],
      ],
      ["/model-hub/datasets/{dataset_id}/baseline/", ["delete", "get", "put"]],
      ["/model-hub/r3/saved-views/", ["get", "post"]],
      ["/model-hub/r3/saved-views/{view_id}/", ["delete"]],
      // head-87 regen: row activity and add-results-to-dataset are published
      // (from-results under {dataset_id}); their exceptions are gone.
      ["/model-hub/datasets/{dataset_id}/rows/{row_id}/activity/", ["get"]],
      ["/model-hub/datasets/{dataset_id}/rows/from-results/", ["post"]],
    ]) {
      expect(isContractedApiPath(template)).toBe(true);
      expect(getContractedApiMethods(template)).toEqual(methods);
      expect(isApiContractExceptionPath(template)).toBe(false);
    }
    expect(isApiContractExceptionPath("/usage/v2/usage-overview/")).toBe(false);
    expect(() => uncontractedApiPath("/model-hub/legacy/")).toThrow(
      "API contract exception path is not registered",
    );
  });

  it("contracts the composed star, decision-tree and jury endpoints", () => {
    const methods = {
      "/model-hub/datasets/{dataset_id}/star/": ["delete", "post"],
      "/model-hub/eval-templates/create-dag/": ["post"],
      "/model-hub/eval-templates/{template_id}/dag/": ["get", "patch"],
      "/model-hub/eval-templates/dag/execute-adhoc/": ["post"],
      "/model-hub/eval-templates/{template_id}/dag/paths/": ["get"],
      "/model-hub/eval-templates/{template_id}/composite/jury/": ["get"],
    };
    for (const [path, expected] of Object.entries(methods)) {
      expect(getContractedApiMethods(path), path).toEqual(expected);
      expect(isApiContractExceptionPath(path), path).toBe(false);
    }
  });

  it("contracts the F06 run-control endpoints", () => {
    const methods = {
      "/model-hub/experiments/v2/{experiment_id}/resume/": ["post"],
      "/model-hub/experiments/v2/{experiment_id}/run-control/": ["get"],
    };
    for (const [path, expected] of Object.entries(methods)) {
      expect(getContractedApiMethods(path), path).toEqual(expected);
      expect(isApiContractExceptionPath(path), path).toBe(false);
    }
  });

  it("does not let generated Management API coverage accidentally shrink", () => {
    expect(Object.keys(API_SURFACE_PATHS).length).toBeGreaterThan(960);
    expect(
      Object.keys(API_SURFACE_CONTRACT.groups["model-hub"]).length,
    ).toBeGreaterThan(360);
    expect(
      Object.keys(API_SURFACE_CONTRACT.groups.tracer).length,
    ).toBeGreaterThan(152);
    expect(
      Object.keys(API_SURFACE_CONTRACT.groups.accounts).length,
    ).toBeGreaterThan(75);
    expect(
      Object.keys(API_SURFACE_CONTRACT.groups.simulate).length,
    ).toBeGreaterThan(100);
    expect(
      Object.keys(API_SURFACE_CONTRACT.groups.agentcc).length,
    ).toBeGreaterThan(100);
    expect(
      Object.keys(API_SURFACE_CONTRACT.groups.usage).length,
    ).toBeGreaterThan(47);
    expect(
      Object.keys(API_SURFACE_CONTRACT.groups["falcon-ai"]).length,
    ).toBeGreaterThan(15);
  });
});
