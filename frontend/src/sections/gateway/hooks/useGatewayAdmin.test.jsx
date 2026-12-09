import { describe, it, expect, vi } from "vitest";
import { renderHook } from "@testing-library/react";
import {
  GATEWAY_ADMIN_ONLY,
  gatewayAdminRefusal,
  isGatewayAdminLevel,
  useGatewayAdmin,
} from "./useGatewayAdmin";

let mockOrgLevel = null;
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: mockOrgLevel }),
}));

// The gateway admin role check (agentcc/permissions.py is_gateway_admin):
// Owner (15) and Admin (8) may change the gateway config; Member (3) and
// Viewer (1) may not.
describe("useGatewayAdmin", () => {
  it.each([
    [15, true],
    [8, true],
    [3, false],
    [1, false],
    [0, false],
    [null, false],
    [undefined, false],
    ["8", false],
    [Number.NaN, false],
  ])("org level %s can edit: %s", (level, canEdit) => {
    expect(isGatewayAdminLevel(level)).toBe(canEdit);
    mockOrgLevel = level;
    const { result } = renderHook(() => useGatewayAdmin());
    expect(result.current).toEqual({
      canEdit,
      disabledReason: canEdit ? null : GATEWAY_ADMIN_ONLY,
    });
  });

  it("says Owner or Admin only", () => {
    expect(GATEWAY_ADMIN_ONLY).toBe("Owner or Admin only");
  });
});

// A refused gateway write (403, error.code GATEWAY_ADMIN_ONLY): the cause and
// next step come from the envelope; anything else is not this refusal.
const LEGACY_MESSAGE =
  "Only an organization Owner or Admin can change the gateway's configuration.";
const refusedBody = (error) => ({
  status: false,
  type: "permission_error",
  code: "permission_denied",
  detail: LEGACY_MESSAGE,
  message: LEGACY_MESSAGE,
  result: LEGACY_MESSAGE,
  error,
});
const ENVELOPE = {
  type: "refusal",
  kind: "auth",
  code: "GATEWAY_ADMIN_ONLY",
  cause:
    "Only Owners and Admins of this organization can change gateway settings.",
  next: "Ask an Owner or Admin of this organization to make the change.",
};

describe("gatewayAdminRefusal", () => {
  it("reads cause and next from an axios error's envelope", () => {
    const error = { response: { status: 403, data: refusedBody(ENVELOPE) } };
    expect(gatewayAdminRefusal(error)).toEqual({
      code: "GATEWAY_ADMIN_ONLY",
      cause: ENVELOPE.cause,
      next: ENVELOPE.next,
      text: `${ENVELOPE.cause} ${ENVELOPE.next}`,
    });
  });

  it("reads the app client's rejected body too", () => {
    const error = { statusCode: 403, ...refusedBody(ENVELOPE) };
    expect(gatewayAdminRefusal(error)?.code).toBe("GATEWAY_ADMIN_ONLY");
  });

  it.each([
    ["no error", null],
    [
      "a legacy 403 with a string error",
      { response: { status: 403, data: refusedBody(LEGACY_MESSAGE) } },
    ],
    [
      "another refusal code",
      {
        response: {
          status: 409,
          data: refusedBody({
            ...ENVELOPE,
            code: "KEYS_NAME_TAKEN",
            kind: "input",
          }),
        },
      },
    ],
    [
      "message text that says refused",
      {
        response: {
          status: 403,
          data: { message: "GATEWAY_ADMIN_ONLY refused" },
        },
      },
    ],
  ])("returns null for %s", (_what, error) => {
    expect(gatewayAdminRefusal(error)).toBeNull();
  });
});
