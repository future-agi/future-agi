import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import SOSLoginPage from "../SOSLoginPage";

vi.mock("src/config-global", () => ({ HOST_API: "https://api.example.test/" }));

const renderAt = (path) =>
  render(
    <MemoryRouter initialEntries={[path]}>
      <SOSLoginPage />
    </MemoryRouter>,
  );

describe("SOSLoginPage", () => {
  let fetchMock;
  let replaceStateSpy;

  beforeEach(() => {
    localStorage.clear();
    fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    replaceStateSpy = vi.spyOn(window.history, "replaceState");
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    replaceStateSpy.mockRestore();
    localStorage.clear();
  });

  it("redeems ?code= with credentials, stores the access token and scrubs the URL", async () => {
    localStorage.setItem("refreshToken", "stale-refresh");
    fetchMock.mockResolvedValue({
      ok: true,
      json: async () => ({ access: "access-token-1", refresh: null }),
    });

    const view = renderAt("/sos?code=one-time-code");

    await waitFor(() =>
      expect(localStorage.getItem("accessToken")).toBe("access-token-1"),
    );
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("https://api.example.test/accounts/handoff/redeem/");
    expect(init.method).toBe("POST");
    expect(init.credentials).toBe("include");
    expect(JSON.parse(init.body)).toEqual({
      code: "one-time-code",
      kind: "sos",
    });
    expect(localStorage.getItem("sosMode")).toBe("true");
    expect(localStorage.getItem("refreshToken")).toBeNull();
    expect(replaceStateSpy).toHaveBeenCalledWith({}, "", "/sos");
    expect(
      await screen.findByText("Page will refresh automatically..."),
    ).toBeInTheDocument();
    view.unmount();
  });

  it("shows an error and calls nothing when the code is missing", async () => {
    renderAt("/sos");

    expect(
      await screen.findByText("Missing SOS handoff code."),
    ).toBeInTheDocument();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(localStorage.getItem("accessToken")).toBeNull();
  });

  it("shows an error and stores nothing when the redeem is refused", async () => {
    fetchMock.mockResolvedValue({ ok: false, json: async () => ({}) });

    renderAt("/sos?code=used-code");

    expect(
      await screen.findByText("SOS handoff code was rejected or expired."),
    ).toBeInTheDocument();
    expect(localStorage.getItem("accessToken")).toBeNull();
    expect(localStorage.getItem("sosMode")).toBeNull();
    expect(replaceStateSpy).not.toHaveBeenCalled();
  });
});
