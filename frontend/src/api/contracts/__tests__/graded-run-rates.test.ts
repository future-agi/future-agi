import { z } from "zod";
import { describe, expect, it } from "vitest";
import {
  SimulateAgentDefinitionsRunsListResponse as Agents,
  SimulateApiHarnessEnvironmentsListResponse as Envs,
  SimulateRunTestsExecutionsListResponse as Executions,
  SimulateV3TestExecutionAnalyticsResponse as Analytics,
} from "../../../generated/api-contracts/api.zod";
import type {
  AgentRunsResponseApi,
  HarnessEnvironmentListResponseApi,
  RunTestExecutionsResponseApi,
  RunAnalyticsV3ResponseApi,
} from "../../../generated/api-contracts/api.schemas";

type Agent = NonNullable<AgentRunsResponseApi["results"]>[number];
type Last = HarnessEnvironmentListResponseApi["results"][number]["last_run"];
type Execution = NonNullable<RunTestExecutionsResponseApi["results"]>[number];
type Summary = RunAnalyticsV3ResponseApi["summary"];
type Equal<A, B> =
  (<T>() => T extends A ? 1 : 2) extends <T>() => T extends B ? 1 : 2
    ? true
    : false;
type Rates<T extends { pass_rate?: unknown; trial_pass_rate: unknown }> = Pick<
  T,
  "pass_rate" | "trial_pass_rate"
>;
type RequiredRates = {
  pass_rate: number | null;
  trial_pass_rate: number | null;
};
// Checked with strictNullChecks: requiredness and nullability are distinct.
const types: [
  Equal<Rates<Agent>, RequiredRates>,
  Equal<Rates<Last>, RequiredRates>,
  Equal<Rates<Summary>, RequiredRates>,
  Equal<
    Rates<Execution>,
    { readonly pass_rate?: number | null; trial_pass_rate: number | null }
  >,
] = [true, true, true, true];

const cases = [
  ["agent", Agents.shape.results.unwrap().element, false],
  ["environment", Envs.shape.results.element.shape.last_run, false],
  ["execution", Executions.shape.results.unwrap().element, true],
  ["analytics", Analytics.shape.summary, false],
] as const;
describe.each(cases)(
  "%s graded rate fields",
  (_name, model, optionalPassRate) => {
    const fields = z.object({
      pass_rate: model.shape.pass_rate,
      trial_pass_rate: model.shape.trial_pass_rate,
    });
    it("accepts null and zero, not strings; retains requiredness", () => {
      expect(types.every(Boolean)).toBe(true);
      for (const rate of [null, 0])
        expect(
          fields.parse({ pass_rate: rate, trial_pass_rate: rate }),
        ).toEqual({ pass_rate: rate, trial_pass_rate: rate });
      expect(
        fields.safeParse({ pass_rate: "0", trial_pass_rate: 0 }).success,
      ).toBe(false);
      expect(
        fields.safeParse({ pass_rate: 0, trial_pass_rate: "0" }).success,
      ).toBe(false);
      expect(fields.safeParse({ trial_pass_rate: 0 }).success).toBe(
        optionalPassRate,
      );
      expect(fields.safeParse({ pass_rate: 0 }).success).toBe(false);
      if (_name !== "analytics")
        expect(
          fields.safeParse({ pass_rate: 101, trial_pass_rate: 0 }).success,
        ).toBe(false);
    });
  },
);
