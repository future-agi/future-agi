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

import { usePromptStreamUrl } from "../usePromptStreamUrl";

const streamUrl = () => renderHook(() => usePromptStreamUrl()).result.current;

describe("usePromptStreamUrl", () => {
  beforeEach(() => {
    sessionStorage.clear();
    mocks.auth = { user: { id: "u1", accessToken: "context-token==" } };
  });

  afterEach(() => {
    sessionStorage.clear();
  });

  it("carries the workspace but never the token", () => {
    sessionStorage.setItem(SS_KEY_WORKSPACE_ID, "ws-1");

    const url = new URL(streamUrl());

    expect(url.origin).toBe("wss://api.example.test");
    expect(url.pathname).toBe("/ws/prompt-stream/");
    expect(url.searchParams.get("workspace_id")).toBe("ws-1");
    expect(url.searchParams.has("token")).toBe(false);
    expect(url.href).not.toContain("context-token");
  });

  it("has no query string without a workspace", () => {
    expect(streamUrl()).toBe("wss://api.example.test/ws/prompt-stream/");
  });

  it("is empty without a signed-in user, so callers fall back to polling", () => {
    mocks.auth = { user: null };

    expect(streamUrl()).toBe("");
  });
});
