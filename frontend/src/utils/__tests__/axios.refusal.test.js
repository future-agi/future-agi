// The shared client keeps a refusal's envelope on the rejected error, and
// the upgrade toast it raises itself shows a refusal's cause and next step in
// the info variant instead of the generic upgrade line.
import { AxiosError } from "axios";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { enqueueSnackbar } from "notistack";
import * as auth from "src/auth/context/jwt/utils";
import client, { endpoints } from "src/utils/axios";
import { parseRefusal } from "src/utils/refusal";
import { getRequestErrorMessage } from "src/utils/errorUtils";

vi.mock("src/config-global", () => ({ HOST_API: "https://offline.invalid" }));
vi.mock("src/utils/Mixpanel", () => ({ resetUser: vi.fn() }));
vi.mock("src/utils/logger", () => ({
  default: { debug: vi.fn(), warn: vi.fn(), error: vi.fn() },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

const originalAdapter = client.defaults.adapter;
const transport = vi.fn();

const CAUSE = "Custom evaluators are not available on this plan.";
const NEXT = "Ask an organization admin to upgrade the plan.";
const ENVELOPE = {
  type: "refusal",
  kind: "limit",
  code: "EVALS_PLAN_FEATURE",
  cause: CAUSE,
  next: NEXT,
};

function rejectHttp(status, data) {
  return async (config) => {
    throw new AxiosError(
      `Request failed with status code ${status}`,
      AxiosError.ERR_BAD_REQUEST,
      config,
      undefined,
      { status, config, headers: {}, data },
    );
  };
}

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  sessionStorage.clear();
  auth.setSession("fake-valid-fa-access");
  transport.mockReset();
  client.defaults.adapter = transport;
  // The generated error schemas still type `error` as a string; in the
  // default (non-strict) mode that is a console warning only.
  vi.spyOn(console, "warn").mockImplementation(() => {});
});

afterEach(() => {
  client.defaults.adapter = originalAdapter;
  vi.restoreAllMocks();
  auth.setSession(null);
  auth.clearTokens();
});

describe("refusal through the shared client", () => {
  it("keeps the envelope and every legacy field on the rejected error", async () => {
    const body = {
      status: false,
      type: "conflict_error",
      code: "conflict",
      detail: CAUSE,
      message: CAUSE,
      result: CAUSE,
      error: ENVELOPE,
    };
    transport.mockImplementationOnce(rejectHttp(409, body));
    const error = await client
      .post(endpoints.gateway.syncApiKeys, {})
      .catch((err) => err);
    expect(error.statusCode).toBe(409);
    expect(error).toMatchObject({
      status: false,
      type: "conflict_error",
      code: "conflict",
      detail: CAUSE,
      message: CAUSE,
      result: CAUSE,
    });
    expect(parseRefusal(error)).toEqual({
      kind: "limit",
      code: "EVALS_PLAN_FEATURE",
      cause: CAUSE,
      next: NEXT,
    });
    expect(getRequestErrorMessage(error)).toBe(`${CAUSE} ${NEXT}`);
  });

  it("shows a 402 upgrade refusal's cause and next step as info", async () => {
    transport.mockImplementationOnce(
      rejectHttp(402, {
        status: false,
        upgrade_required: true,
        error: ENVELOPE,
      }),
    );
    await client.post(endpoints.gateway.syncApiKeys, {}).catch(() => {});
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar).toHaveBeenCalledWith(`${CAUSE} ${NEXT}`, {
      variant: "info",
    });
  });

  it("keeps the 402 upgrade toast for a plain error string", async () => {
    transport.mockImplementationOnce(
      rejectHttp(402, {
        status: false,
        upgrade_required: true,
        error: "Upgrade to use custom evaluators. The provider refused it.",
      }),
    );
    await client.post(endpoints.gateway.syncApiKeys, {}).catch(() => {});
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Upgrade to use custom evaluators. The provider refused it.",
      { variant: "error" },
    );
  });
});
