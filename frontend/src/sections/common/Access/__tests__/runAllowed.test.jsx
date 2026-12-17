// Stop, Resume and Rerun on the experiment page: the role decides when the
// dataset access read is unavailable, a refusal or the server's answer wins.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const h = vi.hoisted(() => ({
  get: vi.fn(),
  endpoints: { develop: {} },
}));

vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => h.get(...args) },
  get endpoints() {
    return h.endpoints;
  },
}));

const { default: useDatasetAccess } = await import("../useDatasetAccess");
const { runAllowed } = await import("../accessModel");

let client;
const wrapper = ({ children }) => (
  <QueryClientProvider client={client}>{children}</QueryClientProvider>
);
const withRoute = () => {
  h.endpoints = {
    develop: { datasetAccess: (id) => `/model-hub/datasets/${id}/access/` },
  };
};
const settled = async () => {
  const hook = renderHook(() => useDatasetAccess("ds-1"), { wrapper });
  await waitFor(() => expect(hook.result.current.status).not.toBe("loading"));
  return hook.result.current;
};

beforeEach(() => {
  h.get.mockReset();
  h.endpoints = { develop: {} };
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
});

afterEach(() => {
  cleanup();
  client.clear();
});

describe("runAllowed", () => {
  it("lets an editor run when this build has no access route, with no request", async () => {
    const access = await settled();
    expect(access.status).toBe("unavailable");
    expect(runAllowed(access, true)).toBe(true);
    expect(runAllowed(access, false)).toBe(false);
    expect(h.get).not.toHaveBeenCalled();
  });

  it("lets an editor run when the read fails for a reason other than a refusal", async () => {
    withRoute();
    h.get.mockRejectedValueOnce({ statusCode: 503 });
    const access = await settled();
    expect(access.status).toBe("unavailable");
    expect(runAllowed(access, true)).toBe(true);
  });

  it.each([403, 404])("hides run actions after a %s refusal", async (code) => {
    withRoute();
    h.get.mockRejectedValueOnce({ statusCode: code });
    const access = await settled();
    expect(runAllowed(access, true)).toBe(false);
  });

  it("follows the server's answer when the read succeeds", async () => {
    withRoute();
    h.get.mockResolvedValueOnce({ data: { me: { perms: { run: false } } } });
    expect(runAllowed(await settled(), true)).toBe(false);

    client.clear();
    h.get.mockResolvedValueOnce({ data: { me: { perms: { run: true } } } });
    const access = await settled();
    expect(runAllowed(access, true)).toBe(true);
    expect(runAllowed(access, false)).toBe(false);
  });

  it("says no while the read is pending", () => {
    expect(runAllowed({ status: "loading", can: {} }, true)).toBe(false);
  });
});
