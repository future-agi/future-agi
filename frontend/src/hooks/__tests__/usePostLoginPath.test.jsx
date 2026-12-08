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

function renderPostLoginPath() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return renderHook(() => usePostLoginPath(), { wrapper }).result.current;
}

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
});
