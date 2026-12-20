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
    interceptors: { response: { use: vi.fn(() => 1), eject: vi.fn() } },
  },
}));

vi.mock("src/utils/logger", () => ({
  default: { warn: vi.fn(), error: vi.fn(), debug: vi.fn() },
}));

import { usePromptStreamUrl } from "../usePromptStreamUrl";

const streamUrl = () => renderHook(() => usePromptStreamUrl()).result.current();

describe("usePromptStreamUrl", () => {
  let fetchMock;

  beforeEach(() => {
    sessionStorage.clear();
    mocks.auth = { user: { id: "u1", accessToken: "context-token==" } };
    let seq = 0;
    fetchMock = vi.fn(async () => {
      seq += 1;
      const ticket = `t${String(seq).padStart(42, "0")}`;
      return { ok: true, status: 200, json: async () => ({ ticket }) };
    });
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    sessionStorage.clear();
  });

  it("carries the workspace in the ticket request and never puts the token in the URL", async () => {
    sessionStorage.setItem(SS_KEY_WORKSPACE_ID, "ws-1");

    const url = new URL(await streamUrl());

    expect(url.origin).toBe("wss://api.example.test");
    expect(url.pathname).toBe("/ws/prompt-stream/");
    expect(url.searchParams.get("ticket")).toMatch(/^[A-Za-z0-9_-]{43}$/);
    expect(url.searchParams.has("token")).toBe(false);
    expect(url.href).not.toContain("context-token");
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

  it("sends an empty ticket query without a workspace", async () => {
    const url = new URL(await streamUrl());

    expect(`${url.origin}${url.pathname}`).toBe(
      "wss://api.example.test/ws/prompt-stream/",
    );
    expect(url.searchParams.get("ticket")).toMatch(/^[A-Za-z0-9_-]{43}$/);
    expect(fetchMock).toHaveBeenCalledWith(
      "https://api.example.test/accounts/handoff/ws-ticket/",
      expect.objectContaining({
        body: JSON.stringify({
          path: "/ws/prompt-stream/",
          query: {},
        }),
      }),
    );
  });

  it("refuses without a signed-in user", async () => {
    mocks.auth = { user: null };

    await expect(streamUrl()).rejects.toThrow("Socket ticket refused");
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
