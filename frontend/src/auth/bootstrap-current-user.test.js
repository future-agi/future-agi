import { beforeEach, describe, expect, it, vi } from "vitest";

import axios from "src/utils/axios";
import { SS_KEY_ORG_ID } from "src/utils/sessionKeys";
import { bootstrapCurrentUser } from "./bootstrap-current-user";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), defaults: { headers: { common: {} } } },
  endpoints: { auth: { me: "/accounts/user-info/" } },
}));

const unavailable = { statusCode: 403, code: "tenant_selection_unavailable" };
const clearQueries = vi.fn();

beforeEach(() => {
  axios.get.mockReset();
  clearQueries.mockClear();
  localStorage.setItem("accessToken", "session-A");
  sessionStorage.setItem(SS_KEY_ORG_ID, "old-org");
  axios.defaults.headers.common = { "X-Workspace-Id": "old-workspace" };
});

describe("current user bootstrap", () => {
  it("retries only the bootstrap read, with the same bearer and no selectors", async () => {
    const response = { data: { id: "user" } };
    axios.get.mockRejectedValueOnce(unavailable).mockResolvedValueOnce(response);
    expect(await bootstrapCurrentUser("session-A", clearQueries)).toBe(response);
    expect(axios.get).toHaveBeenCalledTimes(2);
    expect(axios.get).toHaveBeenLastCalledWith("/accounts/user-info/", {
      headers: {
        Authorization: "Bearer session-A",
        "X-Organization-Id": null,
        "X-Workspace-Id": null,
      },
    });
    expect(sessionStorage.getItem(SS_KEY_ORG_ID)).toBeNull();
    expect(axios.defaults.headers.common).toEqual({});
    expect(clearQueries).toHaveBeenCalledOnce();
  });

  it.each(["saml_scope_conflict", "permission_denied"])(
    "preserves the tab on %s",
    async (code) => {
      const error = { statusCode: 403, code };
      axios.get.mockRejectedValueOnce(error);
      await expect(bootstrapCurrentUser("session-A", clearQueries)).rejects.toBe(
        error,
      );
      expect(axios.get).toHaveBeenCalledOnce();
      expect(clearQueries).not.toHaveBeenCalled();
      expect(sessionStorage.getItem(SS_KEY_ORG_ID)).toBe("old-org");
    },
  );

  it("does not retry a second refusal", async () => {
    axios.get.mockRejectedValue(unavailable);
    await expect(bootstrapCurrentUser("session-A", clearQueries)).rejects.toBe(
      unavailable,
    );
    expect(axios.get).toHaveBeenCalledTimes(2);
  });

  it("does not adopt a response for a replaced session", async () => {
    axios.get
      .mockRejectedValueOnce(unavailable)
      .mockImplementationOnce(async () => {
        localStorage.setItem("accessToken", "session-B");
        return { data: { id: "first-user" } };
      });
    await expect(bootstrapCurrentUser("session-A", clearQueries)).rejects.toThrow(
      "Session changed",
    );
    expect(localStorage.getItem("accessToken")).toBe("session-B");
  });

  it("does not clear a replacement session", async () => {
    axios.get.mockImplementationOnce(async () => {
      localStorage.setItem("accessToken", "session-B");
      throw unavailable;
    });
    await expect(bootstrapCurrentUser("session-A", clearQueries)).rejects.toBe(
      unavailable,
    );
    expect(clearQueries).not.toHaveBeenCalled();
    expect(axios.get).toHaveBeenCalledOnce();
  });
});
