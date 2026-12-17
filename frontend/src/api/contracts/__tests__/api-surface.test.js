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

  it("keeps the endpoint registry backed by generated contracts or documented pending exceptions", () => {
    const entries = Object.entries(API_CONTRACT_EXCEPTIONS);
    const nonAgentcc = entries
      .filter(([, meta]) => meta.group !== "agentcc")
      .map(([path]) => path)
      .sort();
    expect(nonAgentcc).toEqual([
      "/accounts/omega/session-exchange/",
      "/accounts/step-up/passkey/",
      "/accounts/step-up/passkey/options/",
      "/accounts/step-up/password/",
      "/model-hub/datasets/{dataset_id}/classification/",
      "/model-hub/datasets/{dataset_id}/result-reviews/",
      "/model-hub/datasets/{dataset_id}/rows/{row_id}/",
      "/model-hub/datasets/{dataset_id}/schema/",
      "/model-hub/datasets/{dataset_id}/trace-runs/",
      "/model-hub/datasets/{dataset_id}/transfer/",
      "/model-hub/eval-mapping-preview/",
      "/model-hub/eval-templates/dag/inputs/",
      "/model-hub/eval-templates/{template_id}/composite/jury/",
      "/model-hub/eval-templates/{template_id}/composite/jury/config/",
      "/model-hub/experiments/v2/{experiment_id}/frozen-results/",
      "/model-hub/experiments/v2/{experiment_id}/frozen-results/{snapshot_id}/",
      "/model-hub/experiments/v2/{experiment_id}/pairwise/judges/",
      "/model-hub/experiments/v2/{experiment_id}/pairwise/judges/{job_id}/",
      "/model-hub/experiments/v2/{experiment_id}/pairwise/judges/{job_id}/cancel/",
      "/model-hub/experiments/v2/{experiment_id}/pairwise/summary/",
      "/model-hub/experiments/v2/{experiment_id}/run-control/",
      "/model-hub/r4/endpoints/test/",
      "/model-hub/r4/mcp/call/",
      "/model-hub/r4/mcp/list-tools/",
    ]);
    for (const contractedFolderPath of [
      "/model-hub/dataset-folders/",
      "/model-hub/dataset-folders/move-datasets/",
    ]) {
      expect(isContractedApiPath(contractedFolderPath)).toBe(true);
    }
    for (const [template, meta] of entries) {
      expect(isContractedApiPath(template)).toBe(false);
      expect(meta.status).toBe("active_uncontracted");
      expect(meta.next).toContain("apiPath()");
    }
    expect(isApiContractExceptionPath("/usage/v2/usage-overview/")).toBe(false);
    expect(() => uncontractedApiPath("/model-hub/legacy/")).toThrow(
      "API contract exception path is not registered",
    );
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
