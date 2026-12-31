import fs from "node:fs";
import path from "node:path";
import process from "node:process";
import { describe, expect, it } from "vitest";

import apiResponseSchema from "../../../../../api_contracts/host-update/api-response.v1.schema.json";
import { ApiHostUpdateStatusListResponse } from "src/generated/api-contracts/api.zod";
import { normalizeHostUpdateStatus } from "../host-update-status";
import {
  HOST_UPDATE_ENUMS,
  hostUpdateStatusResponseSchema,
} from "../host-update-status.schema";
import {
  fixtures,
  projectedStatusFixtures,
  responseFixture,
  restoreResponse,
  statusFixture,
} from "./fixtures";

function schemaEnum(node) {
  if (node.enum) return node.enum;
  if (node.items?.enum) return node.items.enum;
  return node.anyOf.find((branch) => branch.enum).enum;
}

describe("dedicated host-update-status Zod schema", () => {
  it("stays in exact enum parity with api-response.v1.schema.json", () => {
    const resultProps = apiResponseSchema.properties.result.properties;
    const snapProps = apiResponseSchema.$defs.PublicStatusV1.properties;
    const lastRunProps = snapProps.last_run.anyOf[0].properties;
    const safetyProps = snapProps.safety.properties;

    expect(HOST_UPDATE_ENUMS).toEqual({
      availability: schemaEnum(resultProps.availability),
      resultReasonCode: schemaEnum(resultProps.reason_code),
      freshness: schemaEnum(resultProps.freshness),
      topology: schemaEnum(snapProps.installation.properties.topology),
      runtimeState: schemaEnum(snapProps.versions.properties.runtime_state),
      component: schemaEnum(
        snapProps.versions.properties.components.items.properties.component,
      ),
      observation: schemaEnum(
        snapProps.versions.properties.components.items.properties.observation,
      ),
      channel: schemaEnum(snapProps.policy.properties.channel),
      versionPolicy: schemaEnum(snapProps.policy.properties.version_policy),
      automationMode: schemaEnum(snapProps.automation.properties.mode),
      automationState: schemaEnum(snapProps.automation.properties.state),
      discoveryState: schemaEnum(snapProps.discovery.properties.state),
      verification: schemaEnum(snapProps.discovery.properties.verification),
      reasonCode: schemaEnum(snapProps.discovery.properties.reason_codes),
      downloadState: schemaEnum(snapProps.download.properties.state),
      operationState: schemaEnum(snapProps.operation.properties.state),
      operationKind: schemaEnum(snapProps.operation.properties.kind),
      operationStage: schemaEnum(snapProps.operation.properties.stage),
      operationPhase: schemaEnum(snapProps.operation.properties.phase),
      lastRunKind: schemaEnum(lastRunProps.kind),
      lastRunOutcome: schemaEnum(lastRunProps.outcome),
      fallbackOutcome: schemaEnum(lastRunProps.fallback_outcome),
      forwardResult: schemaEnum(lastRunProps.forward_result),
      restoreState: schemaEnum(safetyProps.restore_state),
      backupState: schemaEnum(safetyProps.backup_state),
      readiness: schemaEnum(safetyProps.readiness),
      automaticRollback: schemaEnum(safetyProps.automatic_rollback),
      operatorAction: schemaEnum(safetyProps.operator_action),
      fallbackStrategy: schemaEnum(safetyProps.fallback_strategy),
      lossWindowQualification: schemaEnum(
        safetyProps.loss_window_qualification,
      ),
      guidanceId: schemaEnum(safetyProps.guidance_id),
    });
  });

  it("matches generated Zod and normalizes every valid fixture", () => {
    const cases = [
      ...fixtures.valid_api.map((entry) => entry.response),
      ...fixtures.valid_status.map((entry) => statusFixture(entry.name)),
      ...projectedStatusFixtures.map((entry) => entry.response),
      responseFixture(),
      restoreResponse(),
    ];

    for (const payload of cases) {
      expect(hostUpdateStatusResponseSchema.safeParse(payload).success).toBe(
        true,
      );
      expect(ApiHostUpdateStatusListResponse.safeParse(payload).success).toBe(
        true,
      );
      expect(normalizeHostUpdateStatus(payload)).toEqual(payload.result);
    }
  });

  it.each([
    [
      "extra top-level key",
      (data) => {
        data.unexpected = true;
      },
    ],
    [
      "extra result key",
      (data) => {
        data.result.unexpected = true;
      },
    ],
    [
      "non-calendar UTC timestamp",
      (data) => {
        data.result.snapshot.generated_at = "2026-02-30T12:00:00Z";
      },
    ],
    [
      "non-Z offset timestamp",
      (data) => {
        data.result.snapshot.generated_at = "2026-10-24T12:00:00+00:00";
      },
    ],
    [
      "duplicate observed_versions",
      (data) => {
        data.result.snapshot.versions.components[0].observed_versions = [
          "v1.51.0",
          "v1.51.0",
        ];
      },
    ],
    [
      "duplicate discovery reason_codes",
      (data) => {
        data.result.snapshot.discovery.reason_codes = [
          "rate_limited",
          "rate_limited",
        ];
      },
    ],
    [
      "duplicate maintenance_window days_of_week",
      (data) => {
        data.result.snapshot.automation.maintenance_window = {
          kind: "interval",
          timezone: "UTC",
          days_of_week: [1, 1],
          start: "01:00",
          end: "02:00",
        };
      },
    ],
    [
      "out-of-range check_interval_seconds",
      (data) => {
        data.result.snapshot.policy.check_interval_seconds = 60;
      },
    ],
    [
      "invalid slot_id pattern",
      (data) => {
        data.result.snapshot.installation.slot_id = "not-32-hex";
      },
    ],
    [
      "invalid operation phase",
      (data) => {
        data.result.snapshot.operation.phase = "not_a_phase";
      },
    ],
  ])("rejects %s cleanly as malformed", (_label, mutate) => {
    const data = restoreResponse();
    mutate(data);

    expect(hostUpdateStatusResponseSchema.safeParse(data).success).toBe(false);
    expect(normalizeHostUpdateStatus(data)).toMatchObject({
      availability: "unavailable",
      reason_code: "malformed",
      snapshot: null,
    });
  });

  it("never imports the generated OpenAPI contract or full API Zod bundle", () => {
    const hostUpdatesDir = path.join(process.cwd(), "src/api/hostUpdates");
    for (const filename of [
      "host-update-status.js",
      "host-update-status.schema.js",
    ]) {
      const source = fs.readFileSync(
        path.join(hostUpdatesDir, filename),
        "utf8",
      );
      expect(source).not.toMatch(/loadOpenApiContract|loadedOpenApiContract/);
      expect(source).not.toMatch(/openapi-contract-lazy/);
      expect(source).not.toMatch(/openapi-contract\.generated/);
      expect(source).not.toMatch(/generated\/api-contracts\/api\.zod/);
    }
  });
});
