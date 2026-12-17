import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { paths } from "src/routes/paths";
import { usePostLoginPath } from "../useDeploymentMode";

vi.mock("src/utils/axios", () => ({
  // Deployment info never arrives, so the hook stays on its default mode.
  default: { get: vi.fn(() => new Promise(() => {})) },
  endpoints: { settings: { v2: { deploymentInfo: "/deployment-info/" } } },
}));

function renderPostLoginPath(mode) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  if (mode) {
    // A cached deployment-info response, as the app holds after the probe.
    client.setQueryData(["deployment-info"], { data: { result: { mode } } });
  }
  const wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return renderHook(() => usePostLoginPath(), { wrapper }).result.current;
}

const FALCON_VALUES = [
  "/dashboard/falcon-ai",
  "/dashboard/falcon-ai/abc",
  "/Dashboard/Falcon-AI",
  "/dashboard%2Ffalcon-ai",
  "/dashboard/settings/connectors",
  "/dashboard/settings/falcon-ai-connectors",
];

describe("post-login path from the stored return value", () => {
  beforeEach(() => {
    localStorage.clear();
  });

  it.each(["/\\\\h", "/\\h", "/\t/h", "//h", "https://h"])(
    "falls back to the default page for a value outside the app (stored=%j)",
    (stored) => {
      localStorage.setItem("redirectUrl", stored);

      expect(renderPostLoginPath()).toBe(paths.dashboard.getstarted);
    },
  );

  it("returns a stored in-app path", () => {
    localStorage.setItem("redirectUrl", "/dashboard/observe?tab=runs");

    expect(renderPostLoginPath()).toBe("/dashboard/observe?tab=runs");
  });

  describe("on self-hosted", () => {
    it.each(FALCON_VALUES)(
      "falls back to get-started for a stored Falcon AI page (stored=%j)",
      (stored) => {
        localStorage.setItem("redirectUrl", stored);

        expect(renderPostLoginPath("oss")).toBe(paths.dashboard.getstarted);
      },
    );

    it("falls back to get-started while the mode is unknown", () => {
      localStorage.setItem("redirectUrl", "/dashboard/falcon-ai");

      expect(renderPostLoginPath()).toBe(paths.dashboard.getstarted);
    });

    it("falls back to get-started for a double-encoded stored value", () => {
      localStorage.setItem("redirectUrl", "/dashboard%252Ffalcon-ai");

      expect(renderPostLoginPath("oss")).toBe(paths.dashboard.getstarted);
    });

    it("keeps a page whose name only starts with falcon-ai", () => {
      localStorage.setItem("redirectUrl", "/dashboard/falcon-ai-x");

      expect(renderPostLoginPath("oss")).toBe("/dashboard/falcon-ai-x");
    });
  });

  describe("on cloud", () => {
    it.each(FALCON_VALUES)(
      "keeps a stored Falcon AI page (stored=%j)",
      (stored) => {
        localStorage.setItem("redirectUrl", stored);

        expect(renderPostLoginPath("cloud")).toBe(stored);
      },
    );

    it("defaults to Falcon AI when nothing is stored", () => {
      expect(renderPostLoginPath("cloud")).toBe(paths.dashboard.falconAI);
    });
  });
});
