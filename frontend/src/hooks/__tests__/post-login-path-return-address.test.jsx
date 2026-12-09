import React from "react";
import { renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { usePostLoginPath } from "src/hooks/useDeploymentMode";
import {
  FOREIGN_RETURN_ADDRESSES,
  SAME_SITE_RETURN_ADDRESSES,
} from "src/auth/__tests__/return-address-fixtures";
import { ensureWebStorage } from "src/sections/omega/shell/__tests__/test-providers";

// Sign-in, sign-up, two-step sign-in and the auth guard all go to this path,
// so a stored return address that would leave this site must not come back.

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: vi.fn(() => new Promise(() => {})) },
  };
});

ensureWebStorage();

function postLoginPath() {
  const client = new QueryClient();
  client.setQueryData(["deployment-info"], {
    data: { result: { mode: "oss" } },
  });
  const wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return renderHook(() => usePostLoginPath(), { wrapper }).result.current;
}

beforeEach(() => {
  localStorage.clear();
  vi.stubEnv("VITE_OMEGA_CONSOLE", "1");
});
afterEach(() => {
  localStorage.clear();
  vi.unstubAllEnvs();
});

describe("where sign-in goes with a stored return address", () => {
  it.each(FOREIGN_RETURN_ADDRESSES)(
    "the default landing instead of %s",
    (_label, value) => {
      localStorage.setItem("redirectUrl", value);

      expect(postLoginPath()).toBe("/dashboard/home");
    },
  );

  it.each(SAME_SITE_RETURN_ADDRESSES)("%s", (value) => {
    localStorage.setItem("redirectUrl", value);

    expect(postLoginPath()).toBe(value);
  });
});
