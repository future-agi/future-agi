import { describe, expect, expectTypeOf, it } from "vitest";

import type {
  HarnessDraftItemApi,
  HarnessVersionApi,
} from "src/generated/api-contracts/api.schemas";
import {
  SimulateApiHarnessEnvironmentsDraftsResponse,
  SimulateApiHarnessEnvironmentsVersionsAgentDiscardAgentVersionResponse,
  SimulateApiHarnessEnvironmentsVersionsLockVersionResponse,
  SimulateApiHarnessEnvironmentsVersionsMoveDefaultResponse,
  SimulateApiHarnessEnvironmentsVersionsResponse,
  SimulateApiHarnessEnvironmentsVersionsUnlockVersionResponse,
} from "src/generated/api-contracts/api.zod";

type NullableProvenance = {
  source_kind?: string | null;
  bundle_digest?: string | null;
  built_at?: string | null;
};

it("includes null in version and draft provenance types", () => {
  expectTypeOf<
    Pick<HarnessVersionApi, keyof NullableProvenance>
  >().toEqualTypeOf<NullableProvenance>();
  expectTypeOf<
    Pick<HarnessDraftItemApi, keyof NullableProvenance>
  >().toEqualTypeOf<NullableProvenance>();
});

const versionResponses = [
  SimulateApiHarnessEnvironmentsVersionsResponse,
  SimulateApiHarnessEnvironmentsVersionsMoveDefaultResponse,
  SimulateApiHarnessEnvironmentsVersionsAgentDiscardAgentVersionResponse,
  SimulateApiHarnessEnvironmentsVersionsLockVersionResponse,
  SimulateApiHarnessEnvironmentsVersionsUnlockVersionResponse,
];

const rows = [
  ...versionResponses.flatMap((response) => [
    response.shape.agent.element,
    response.shape.environment.element,
    response.shape.suite.element,
  ]),
  SimulateApiHarnessEnvironmentsDraftsResponse.shape.environment.unwrap(),
  SimulateApiHarnessEnvironmentsDraftsResponse.shape.suite.unwrap(),
];

describe.each(rows.map((row, index) => ({ row, index })))(
  "generated version row $index",
  ({ row }) => {
    it("accepts null, omitted and populated provenance while rejecting wrong types", () => {
      for (const [field, populated] of [
        ["source_kind", "bundle"],
        ["bundle_digest", `sha256:${"a".repeat(64)}`],
        ["built_at", "2026-12-01T10:00:00Z"],
      ] as const) {
        const schema = row.shape[field];
        expect(schema.parse(null)).toBeNull();
        expect(schema.parse(undefined)).toBeUndefined();
        expect(schema.parse(populated)).toBe(populated);
        expect(schema.safeParse(42).success).toBe(false);
      }
    });
  },
);
