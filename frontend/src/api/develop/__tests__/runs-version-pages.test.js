import { beforeEach, describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import { fetchReadPages } from "../runs";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: {},
}));

const V1 = "00000000-0000-0000-0000-000000000001";
const V2 = "00000000-0000-0000-0000-000000000002";
const V3 = "00000000-0000-0000-0000-000000000003";

function page(offset, runId, version, label, outdated) {
  return {
    data: {
      status: true,
      result: {
        count: 2,
        offset,
        has_more: offset === 0,
        next: offset === 0 ? 1 : null,
        pinned_run_id: null,
        results: [{ run_id: runId }],
        metric_defs: [
          {
            key: "metric",
            template_id: "template",
            latest_version: "v3",
            latest_version_id: V3,
            runs: [runId],
            versions: { [runId]: version },
            version_labels: { [runId]: label },
            version_actions: {
              [runId]: {
                kind: "external",
                metric_id: `local-${runId}`,
                experiment_id: null,
                reason: null,
              },
            },
            local_metric_ids: { [runId]: `local-${runId}` },
            uem_ids: { [runId]: `local-${runId}` },
            outdated_runs: outdated ? [runId] : [],
          },
        ],
      },
    },
  };
}

beforeEach(() => vi.clearAllMocks());

describe("Version metadata across catalog pages", () => {
  it.each([false, true])(
    "retains every immutable label and drift membership (%s)",
    async (secondOutdated) => {
      axios.get
        .mockResolvedValueOnce(page(0, "a", V1, "v1", true))
        .mockResolvedValueOnce(
          page(
            1,
            "b",
            secondOutdated ? V2 : V3,
            secondOutdated ? "v2" : "v3",
            secondOutdated,
          ),
        );
      const response = await fetchReadPages("/model-hub/datasets/d/runs/", {});
      expect(axios.get.mock.calls.map(([, config]) => config.params)).toEqual([
        { offset: 0 },
        { offset: 1 },
      ]);
      expect(response.data.result.results).toEqual([
        { run_id: "a" },
        { run_id: "b" },
      ]);
      expect(response.data.result.metric_defs).toEqual([
        {
          key: "metric",
          template_id: "template",
          latest_version: "v3",
          latest_version_id: V3,
          runs: ["a", "b"],
          versions: { a: V1, b: secondOutdated ? V2 : V3 },
          version_labels: { a: "v1", b: secondOutdated ? "v2" : "v3" },
          version_actions: {
            a: {
              kind: "external",
              metric_id: "local-a",
              experiment_id: null,
              reason: null,
            },
            b: {
              kind: "external",
              metric_id: "local-b",
              experiment_id: null,
              reason: null,
            },
          },
          local_metric_ids: { a: "local-a", b: "local-b" },
          uem_ids: { a: "local-a", b: "local-b" },
          outdated_runs: secondOutdated ? ["a", "b"] : ["a"],
          versions_differ: true,
        },
      ]);
    },
  );
});
