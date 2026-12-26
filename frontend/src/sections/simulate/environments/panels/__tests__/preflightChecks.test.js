import { describe, it, expect } from "vitest";
import {
  PREFLIGHT_FIELD,
  checkOfProbe,
  fieldsOfCheck,
  fixFields,
} from "../preflightChecks";

const failed = (id, missing = []) => ({ id, status: "failed", missing });

describe("fieldsOfCheck", () => {
  it("sends a value to its own input and never to another value's field", () => {
    expect(
      fieldsOfCheck(failed("credentials_valid", ["LIVEKIT_API_SECRET"])),
    ).toEqual([
      "value-to-update-LIVEKIT_API_SECRET",
      "value-file-LIVEKIT_API_SECRET",
      "env-value-LIVEKIT_API_SECRET",
      "agent-key-LIVEKIT_API_SECRET",
      PREFLIGHT_FIELD.secret,
    ]);
    // A key the code reads has no form field: only the values-to-update input can fix it.
    expect(
      fieldsOfCheck(failed("credentials_valid", ["OPENAI_API_KEY"])),
    ).toEqual([
      "value-to-update-OPENAI_API_KEY",
      "value-file-OPENAI_API_KEY",
      "env-value-OPENAI_API_KEY",
      "agent-key-OPENAI_API_KEY",
    ]);
    expect(
      fieldsOfCheck(failed("connected_agent_keys", ["VAPI_API_KEY"])),
    ).toEqual([
      "value-to-update-VAPI_API_KEY",
      "value-file-VAPI_API_KEY",
      "env-value-VAPI_API_KEY",
      "agent-key-VAPI_API_KEY",
      PREFLIGHT_FIELD.key,
      PREFLIGHT_FIELD.agentKeys,
    ]);
    // The agent lookup names the keys too, but the agent field is what it asks to check.
    expect(
      fieldsOfCheck(failed("provider_target", ["LIVEKIT_API_KEY"]))[0],
    ).toBe(PREFLIGHT_FIELD.agent);
    expect(fieldsOfCheck(failed("phone_routing"))).toEqual([
      PREFLIGHT_FIELD.phone,
    ]);
    expect(fieldsOfCheck(failed("packaging"))).toEqual([]);
    expect(fieldsOfCheck(failed("prebuild_gate"))).toEqual([
      PREFLIGHT_FIELD.repo,
      PREFLIGHT_FIELD.upload,
    ]);
  });

  it("matches warn checks in checkOfProbe and prioritizes failed checks before warn checks in fixFields", () => {
    const warnProbeCheck = {
      id: "credentials_valid",
      status: "warn",
      missing: ["OPENAI_API_KEY"],
    };
    const warnGateCheck = { id: "prebuild_gate", status: "warn", missing: [] };
    const failedTargetCheck = {
      id: "provider_target",
      status: "failed",
      missing: [],
    };

    expect(
      checkOfProbe({ checks: [warnProbeCheck] }, { provider: "openai" }),
    ).toEqual(warnProbeCheck);
    expect(fixFields({ checks: [warnGateCheck, warnProbeCheck] })).toEqual([
      PREFLIGHT_FIELD.repo,
      PREFLIGHT_FIELD.upload,
      "value-to-update-OPENAI_API_KEY",
      "value-file-OPENAI_API_KEY",
      "env-value-OPENAI_API_KEY",
      "agent-key-OPENAI_API_KEY",
    ]);
    expect(fixFields({ checks: [warnGateCheck, failedTargetCheck] })).toEqual([
      PREFLIGHT_FIELD.agent,
      PREFLIGHT_FIELD.repo,
      PREFLIGHT_FIELD.upload,
    ]);
  });
});
