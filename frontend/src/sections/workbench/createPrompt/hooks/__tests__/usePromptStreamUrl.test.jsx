import { renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { SS_KEY_WORKSPACE_ID } from "src/utils/sessionKeys";

const mocks = vi.hoisted(() => ({
  auth: { user: null },
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => mocks.auth,
}));

vi.mock("src/config-global", () => ({
  HOST_API: "https://api.example.test/",
}));

vi.mock("src/utils/axios", () => ({
  default: {
    defaults: { headers: { common: {} } },
    interceptors: {
      response: {
        use: vi.fn(() => 0),
        eject: vi.fn(),
      },
    },
  },
}));

vi.mock("src/utils/logger", () => ({
  default: { warn: vi.fn(), error: vi.fn(), info: vi.fn() },
}));

import { usePromptStreamUrl } from "../usePromptStreamUrl";

describe("usePromptStreamUrl", () => {
  let fetchMock;

  beforeEach(() => {
    sessionStorage.clear();
    mocks.auth = { user: { id: "u1", accessToken: "context-token==" } };
    let seq = 0;
    fetchMock = vi.fn(async () => {
      seq += 1;
      return {
        ok: true,
        status: 200,
        json: async () => ({ ticket: `t${String(seq).padStart(42, "0")}` }),
      };
    });
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    sessionStorage.clear();
  });

  it("exchanges the token for a ticket carrying the workspace, never placing the token in the URL", async () => {
    sessionStorage.setItem(SS_KEY_WORKSPACE_ID, "ws-1");

    const { result } = renderHook(() => usePromptStreamUrl());
    const href = await result.current();
    const url = new URL(href);

    expect(url.origin).toBe("wss://api.example.test");
    expect(url.pathname).toBe("/ws/prompt-stream/");
    expect(url.searchParams.get("ticket")).toMatch(/^[A-Za-z0-9_-]{43}$/);
    expect(url.searchParams.has("token")).toBe(false);
    expect(href).not.toContain("context-token");
    expect(fetchMock).toHaveBeenCalledWith(
      "https://api.example.test/accounts/handoff/ws-ticket/",
      expect.objectContaining({
        method: "POST",
        headers: expect.objectContaining({
          Authorization: "Bearer context-token==",
        }),
        body: JSON.stringify({
          path: "/ws/prompt-stream/",
          query: { workspace_id: "ws-1" },
        }),
      }),
    );
  });

  it("omits workspace_id from the ticket query without a workspace", async () => {
    const { result } = renderHook(() => usePromptStreamUrl());
    const href = await result.current();
    const url = new URL(href);

    expect(`${url.origin}${url.pathname}`).toBe(
      "wss://api.example.test/ws/prompt-stream/",
    );
    expect(url.searchParams.get("ticket")).toMatch(/^[A-Za-z0-9_-]{43}$/);
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({
      path: "/ws/prompt-stream/",
      query: {},
    });
  });

  it("rejects without minting a ticket when there is no signed-in user", async () => {
    mocks.auth = { user: null };

    const { result } = renderHook(() => usePromptStreamUrl());

    await expect(result.current()).rejects.toThrow();
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
