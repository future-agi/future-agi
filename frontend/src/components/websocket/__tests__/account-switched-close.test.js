import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: { auth: { me: "/accounts/user-info/" } },
}));
vi.mock("src/utils/recaptchaService", () => ({ getRecaptchaToken: vi.fn() }));

import { enqueueSnackbar } from "notistack";
import {
  ACCOUNT_SWITCHED_CLOSE_CODE,
  ACCOUNT_SWITCHED_CLOSE_REASON,
  ACCOUNT_SWITCHED_MESSAGE,
  isAccountSwitchedClose,
  notifyAccountSwitchedClose,
} from "../socket-auth";

describe("account-switched 4001 close helper", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("shows the reload message on a 4001 account_switched close", () => {
    const event = {
      code: ACCOUNT_SWITCHED_CLOSE_CODE,
      reason: ACCOUNT_SWITCHED_CLOSE_REASON,
    };
    expect(isAccountSwitchedClose(event)).toBe(true);
    expect(notifyAccountSwitchedClose(event)).toBe(true);
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar).toHaveBeenCalledWith(ACCOUNT_SWITCHED_MESSAGE, {
      variant: "error",
      key: ACCOUNT_SWITCHED_CLOSE_REASON,
      preventDuplicate: true,
    });
  });

  it("stays silent on other 4001 closes and non-4001 closes", () => {
    for (const event of [
      { code: 4001 },
      { code: 4001, reason: "" },
      { code: 4002, reason: ACCOUNT_SWITCHED_CLOSE_REASON },
      { code: 4003, reason: ACCOUNT_SWITCHED_CLOSE_REASON },
      undefined,
    ]) {
      expect(isAccountSwitchedClose(event)).toBe(false);
      expect(notifyAccountSwitchedClose(event)).toBe(false);
    }
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });
});
