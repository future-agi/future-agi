import { beforeEach, describe, expect, it, vi } from "vitest";

import axios from "src/utils/axios";
import {
  SS_KEY_ORG_ID,
  SS_KEY_WORKSPACE_ID,
  SS_KEY_WORKSPACE_ORG_ID,
} from "src/utils/sessionKeys";
import { bootstrapCurrentUser } from "./bootstrap-current-user";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), defaults: { headers: { common: {} } } },
  endpoints: { auth: { me: "/accounts/user-info/" } },
}));

const ME = "/accounts/user-info/";
const BEARER = "Bearer session-A";
const unavailable = { statusCode: 403, code: "tenant_selection_unavailable" };
const clearQueries = vi.fn();
const run = () => bootstrapCurrentUser("session-A", clearQueries);

const tabSelection = () => ({
  org: sessionStorage.getItem(SS_KEY_ORG_ID),
  workspace: sessionStorage.getItem(SS_KEY_WORKSPACE_ID),
  workspaceOrg: sessionStorage.getItem(SS_KEY_WORKSPACE_ORG_ID),
});

const pinnedSelection = {
  org: "org-old",
  workspace: "ws-old",
  workspaceOrg: "org-old",
};

const pinnedDefaults = {
  Authorization: BEARER,
  "X-Organization-Id": "org-old",
  "X-Workspace-Id": "ws-old",
};

beforeEach(() => {
  axios.get.mockReset();
  clearQueries.mockReset();
  localStorage.clear();
  sessionStorage.clear();
  localStorage.setItem("accessToken", "session-A");
  sessionStorage.setItem(SS_KEY_ORG_ID, "org-old");
  sessionStorage.setItem(SS_KEY_WORKSPACE_ID, "ws-old");
  sessionStorage.setItem(SS_KEY_WORKSPACE_ORG_ID, "org-old");
  axios.defaults.headers.common = { ...pinnedDefaults };
});

describe("reading the signed-in user at start-up", () => {
  it("asks for the tab's pinned organization with the session's bearer", async () => {
    const response = { data: { id: "user-1" } };
    axios.get.mockResolvedValueOnce(response);

    expect(await run()).toBe(response);

    expect(axios.get).toHaveBeenCalledOnce();
    expect(axios.get).toHaveBeenCalledWith(ME, {
      headers: { Authorization: BEARER, "X-Organization-Id": "org-old" },
    });
    expect(tabSelection()).toEqual(pinnedSelection);
    expect(clearQueries).not.toHaveBeenCalled();
  });

  it("sends no organization header when the tab has none pinned", async () => {
    sessionStorage.removeItem(SS_KEY_ORG_ID);
    axios.get.mockResolvedValueOnce({ data: { id: "user-1" } });

    await run();

    expect(axios.get).toHaveBeenCalledWith(ME, {
      headers: { Authorization: BEARER },
    });
  });

  it("forgets an unavailable selection and asks once more with the same bearer", async () => {
    const response = { data: { id: "user-1" } };
    axios.get.mockRejectedValueOnce(unavailable).mockResolvedValueOnce(response);

    expect(await run()).toBe(response);

    expect(axios.get).toHaveBeenCalledTimes(2);
    expect(axios.get).toHaveBeenLastCalledWith(ME, {
      headers: {
        Authorization: BEARER,
        "X-Organization-Id": null,
        "X-Workspace-Id": null,
      },
    });
    expect(tabSelection()).toEqual({
      org: null,
      workspace: null,
      workspaceOrg: null,
    });
    // Only the selection defaults go; the session's bearer stays.
    expect(axios.defaults.headers.common).toEqual({ Authorization: BEARER });
    expect(localStorage.getItem("accessToken")).toBe("session-A");
    // The previous organization's cached answers are gone before the retry.
    expect(clearQueries).toHaveBeenCalledOnce();
    expect(clearQueries.mock.invocationCallOrder[0]).toBeLessThan(
      axios.get.mock.invocationCallOrder[1],
    );
  });

  it.each([
    [
      "a 403 for another reason",
      { statusCode: 403, code: "permission_denied" },
    ],
    ["a scope conflict", { statusCode: 403, code: "saml_scope_conflict" }],
    ["a 401 with the same code", { ...unavailable, statusCode: 401 }],
    ["a 500 with the same code", { ...unavailable, statusCode: 500 }],
    [
      "a network failure",
      { message: "Network Error", transportCode: "ERR_NETWORK" },
    ],
  ])("keeps the tab's selection after %s", async (_label, error) => {
    axios.get.mockRejectedValueOnce(error);

    await expect(run()).rejects.toBe(error);

    expect(axios.get).toHaveBeenCalledOnce();
    expect(clearQueries).not.toHaveBeenCalled();
    expect(tabSelection()).toEqual(pinnedSelection);
    expect(axios.defaults.headers.common).toEqual(pinnedDefaults);
  });

  it("asks only once more when the retry is refused too", async () => {
    const second = { ...unavailable };
    axios.get.mockRejectedValueOnce(unavailable).mockRejectedValueOnce(second);

    await expect(run()).rejects.toBe(second);

    expect(axios.get).toHaveBeenCalledTimes(2);
  });

  it("leaves the tab alone when another sign-in replaced the session first", async () => {
    axios.get.mockImplementationOnce(async () => {
      localStorage.setItem("accessToken", "session-B");
      throw unavailable;
    });

    await expect(run()).rejects.toBe(unavailable);

    expect(axios.get).toHaveBeenCalledOnce();
    expect(clearQueries).not.toHaveBeenCalled();
    expect(tabSelection()).toEqual(pinnedSelection);
  });

  it("does not return an answer that arrives after the session was replaced", async () => {
    axios.get
      .mockRejectedValueOnce(unavailable)
      .mockImplementationOnce(async () => {
        localStorage.setItem("accessToken", "session-B");
        return { data: { id: "user-1" } };
      });

    await expect(run()).rejects.toThrow(
      "Session changed while resolving the organization",
    );

    expect(localStorage.getItem("accessToken")).toBe("session-B");
  });
});
