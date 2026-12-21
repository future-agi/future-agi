import { beforeEach, describe, expect, it, vi } from "vitest";

const axios = vi.hoisted(() => ({
  get: vi.fn(),
  defaults: { headers: { common: {} } },
}));

vi.mock("src/utils/axios", () => ({
  default: axios,
  endpoints: { auth: { me: "/accounts/user-info/" } },
}));

import {
  SessionReplacedError,
  bootstrapCurrentUser,
  isSessionReplaced,
} from "./bootstrap-current-user";

const TOKEN = "synthetic-access";
const BEARER = `Bearer ${TOKEN}`;
const USER = { id: "user-1", email: "user@example.com" };

// The shared axios instance rejects with the response body plus its status as
// `statusCode` (src/utils/axios.js), so the refusals here take that shape.
const selectionUnavailable = (kind) => ({
  status: false,
  type: "permission_error",
  code: "tenant_selection_unavailable",
  detail: `Access denied to this ${kind}`,
  message: `Access denied to this ${kind}`,
  result: `Access denied to this ${kind}`,
  statusCode: 403,
  transportCode: "ERR_BAD_REQUEST",
});

const otherRefusal = () => ({
  status: false,
  type: "permission_error",
  code: "permission_denied",
  detail: "You do not have permission to perform this action.",
  message: "You do not have permission to perform this action.",
  result: "You do not have permission to perform this action.",
  statusCode: 403,
  transportCode: "ERR_BAD_REQUEST",
});

const pinSelection = () => {
  sessionStorage.setItem("organizationId", "org-saved");
  sessionStorage.setItem("organizationName", "Saved org");
  sessionStorage.setItem("organizationRole", "Owner");
  sessionStorage.setItem("orgLevel", "15");
  sessionStorage.setItem("workspaceId", "ws-saved");
  sessionStorage.setItem("workspaceName", "Saved workspace");
  sessionStorage.setItem("workspaceRole", "workspace_admin");
  sessionStorage.setItem("wsLevel", "8");
  sessionStorage.setItem("workspaceOrgId", "org-saved");
  axios.defaults.headers.common["X-Organization-Id"] = "org-saved";
  axios.defaults.headers.common["X-Workspace-Id"] = "ws-saved";
};

const headersOfRead = (index) => axios.get.mock.calls[index][1].headers;

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  axios.get.mockReset();
  axios.defaults.headers.common = {};
  localStorage.setItem("accessToken", TOKEN);
});

describe("bootstrapCurrentUser", () => {
  it("asks for the pinned organization with the session's bearer", async () => {
    pinSelection();
    axios.get.mockResolvedValue({ data: USER });

    const current = await bootstrapCurrentUser(TOKEN);

    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(axios.get).toHaveBeenCalledWith("/accounts/user-info/", {
      timeout: 15000,
      headers: { Authorization: BEARER, "X-Organization-Id": "org-saved" },
    });
    expect(current).toEqual({ user: USER, accessToken: TOKEN });
  });

  it("sends no organization header when none is pinned", async () => {
    axios.get.mockResolvedValue({ data: USER });

    await bootstrapCurrentUser(TOKEN);

    // null keeps any default organization header off this one read; the
    // axios tests show that such a header is not sent.
    expect(headersOfRead(0)).toEqual({
      Authorization: BEARER,
      "X-Organization-Id": null,
    });
  });

  it("forgets an unavailable selection and asks once more with the same bearer", async () => {
    pinSelection();
    axios.get
      .mockRejectedValueOnce(selectionUnavailable("organization"))
      .mockResolvedValueOnce({ data: USER });

    const current = await bootstrapCurrentUser(TOKEN);

    expect(current).toEqual({ user: USER, accessToken: TOKEN });
    expect(axios.get).toHaveBeenCalledTimes(2);
    expect(headersOfRead(1)).toEqual({ Authorization: BEARER });
    [
      "organizationId",
      "organizationName",
      "organizationRole",
      "orgLevel",
      "workspaceId",
      "workspaceName",
      "workspaceRole",
      "wsLevel",
      "workspaceOrgId",
    ].forEach((key) => expect(sessionStorage.getItem(key)).toBeNull());
    // The defaults that carried the selection are gone too, so nothing names
    // the forgotten organization or workspace on the second read.
    expect(axios.defaults.headers.common).not.toHaveProperty(
      "X-Organization-Id",
    );
    expect(axios.defaults.headers.common).not.toHaveProperty("X-Workspace-Id");
    expect(localStorage.getItem("accessToken")).toBe(TOKEN);
  });

  it("forgets an unavailable workspace the same way", async () => {
    pinSelection();
    axios.get
      .mockRejectedValueOnce(selectionUnavailable("workspace"))
      .mockResolvedValueOnce({ data: USER });

    await bootstrapCurrentUser(TOKEN);

    expect(axios.get).toHaveBeenCalledTimes(2);
    expect(sessionStorage.getItem("workspaceId")).toBeNull();
    expect(sessionStorage.getItem("organizationId")).toBeNull();
  });

  it("asks only once more when the second read is refused too", async () => {
    pinSelection();
    const second = selectionUnavailable("organization");
    axios.get
      .mockRejectedValueOnce(selectionUnavailable("organization"))
      .mockRejectedValueOnce(second);

    await expect(bootstrapCurrentUser(TOKEN)).rejects.toBe(second);
    expect(axios.get).toHaveBeenCalledTimes(2);
  });

  it("does not ask again when the read is refused for another reason", async () => {
    pinSelection();
    const refusal = otherRefusal();
    axios.get.mockRejectedValue(refusal);

    await expect(bootstrapCurrentUser(TOKEN)).rejects.toBe(refusal);
    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(sessionStorage.getItem("organizationId")).toBe("org-saved");
    expect(sessionStorage.getItem("workspaceId")).toBe("ws-saved");
  });

  // Only a 403 that names the unavailable selection forgets it. The same code
  // on another status, another 403 and a failed request leave the tab as it
  // was and are not asked again.
  it.each([
    ["a scope conflict", { ...otherRefusal(), code: "saml_scope_conflict" }],
    [
      "a 401 with the same code",
      { ...selectionUnavailable("organization"), statusCode: 401 },
    ],
    [
      "a 500 with the same code",
      { ...selectionUnavailable("organization"), statusCode: 500 },
    ],
    [
      "a network failure",
      { message: "Network Error", transportCode: "ERR_NETWORK" },
    ],
  ])("keeps the tab's selection after %s", async (_label, error) => {
    pinSelection();
    axios.get.mockRejectedValue(error);

    await expect(bootstrapCurrentUser(TOKEN)).rejects.toBe(error);
    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(sessionStorage.getItem("organizationId")).toBe("org-saved");
    expect(sessionStorage.getItem("workspaceId")).toBe("ws-saved");
    expect(axios.defaults.headers.common).toEqual({
      "X-Organization-Id": "org-saved",
      "X-Workspace-Id": "ws-saved",
    });
  });

  it("leaves the tab alone when another sign-in replaced the session first", async () => {
    pinSelection();
    axios.get.mockImplementationOnce(async () => {
      localStorage.setItem("accessToken", "next-access");
      throw selectionUnavailable("organization");
    });

    const outcome = bootstrapCurrentUser(TOKEN);

    await expect(outcome).rejects.toBeInstanceOf(SessionReplacedError);
    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(sessionStorage.getItem("organizationId")).toBe("org-saved");
    expect(sessionStorage.getItem("workspaceId")).toBe("ws-saved");
    expect(sessionStorage.getItem("workspaceOrgId")).toBe("org-saved");
    expect(axios.defaults.headers.common).toEqual({
      "X-Organization-Id": "org-saved",
      "X-Workspace-Id": "ws-saved",
    });
    expect(localStorage.getItem("accessToken")).toBe("next-access");
  });

  it("doesn't return an answer that arrives after the session was replaced", async () => {
    pinSelection();
    axios.get.mockImplementationOnce(async () => {
      localStorage.setItem("accessToken", "next-access");
      return { data: USER };
    });

    const error = await bootstrapCurrentUser(TOKEN).catch((reason) => reason);

    expect(isSessionReplaced(error)).toBe(true);
    expect(error).not.toHaveProperty("user");
    expect(sessionStorage.getItem("organizationId")).toBe("org-saved");
  });

  it("doesn't return the second answer when the session was replaced during it", async () => {
    pinSelection();
    axios.get
      .mockRejectedValueOnce(selectionUnavailable("organization"))
      .mockImplementationOnce(async () => {
        localStorage.setItem("accessToken", "next-access");
        return { data: USER };
      });

    await expect(bootstrapCurrentUser(TOKEN)).rejects.toBeInstanceOf(
      SessionReplacedError,
    );
    expect(axios.get).toHaveBeenCalledTimes(2);
  });

  it("treats a sign-out during the read as a replaced session", async () => {
    axios.get.mockImplementationOnce(async () => {
      localStorage.removeItem("accessToken");
      throw otherRefusal();
    });

    await expect(bootstrapCurrentUser(TOKEN)).rejects.toBeInstanceOf(
      SessionReplacedError,
    );
  });

  it("returns the answer of the session's own renewed token", async () => {
    // An expired token is renewed by the client, which stores the renewed
    // token and asks again with it; that answer belongs to the stored token.
    axios.get.mockImplementationOnce(async () => {
      localStorage.setItem("accessToken", "renewed-access");
      return {
        data: USER,
        config: { headers: { Authorization: "Bearer renewed-access" } },
      };
    });

    const current = await bootstrapCurrentUser(TOKEN);

    expect(current).toEqual({ user: USER, accessToken: "renewed-access" });
  });
});
