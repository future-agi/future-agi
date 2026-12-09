import { describe, expect, it } from "vitest";

import {
  TracerDashboardQueryResponse,
  TracerDashboardWidgetsExecuteQueryResponse,
  TracerDashboardWidgetsPreviewQueryResponse,
} from "src/generated/api-contracts/api.zod";
import swagger from "../../../../../api_contracts/openapi/swagger.json";

const metric = {
  id: "cost",
  name: "Cost",
  aggregation: "sum",
  unit: "$",
  series: [],
};
const result = {
  metrics: [metric],
  time_range: { start: "2026-10-01", end: "2026-10-02" },
  granularity: "day",
};

describe("dashboard estimate disclosure contract", () => {
  it.each(["DashboardQueryResult", "DashboardQueryMetricResult"])(
    "publishes estimated as an optional boolean on %s",
    (name) => {
      const schema = swagger.definitions[name];
      expect(schema.properties.estimated).toMatchObject({ type: "boolean" });
      expect(schema.required ?? []).not.toContain("estimated");
    },
  );

  it.each([
    ["query", TracerDashboardQueryResponse],
    ["saved widget", TracerDashboardWidgetsExecuteQueryResponse],
    ["preview", TracerDashboardWidgetsPreviewQueryResponse],
  ])(
    "preserves estimate flags and accepts legacy %s responses",
    (_, schema) => {
      const legacy = { status: true, result };
      expect(schema.parse(legacy)).toEqual(legacy);

      const sampled = {
        status: true,
        result: {
          ...result,
          estimated: true,
          metrics: [
            { ...metric, estimated: true },
            { ...metric, id: "exact", estimated: false },
          ],
        },
      };
      expect(schema.parse(sampled)).toEqual(sampled);
    },
  );
});
