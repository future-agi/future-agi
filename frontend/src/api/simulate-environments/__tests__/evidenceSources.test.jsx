import { describe, it, expect, vi } from "vitest";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("src/utils/axios", () => ({ default: { put: vi.fn() } }));

const { default: axios } = await import("src/utils/axios");
const { useUpdateWorkspaceProductionScenarios } = await import(
  "../evidenceSources"
);
const { harnessEnvironmentKey } = await import("../environment");

const ENV = "11111111-1111-1111-1111-111111111111";
const WORKSPACE = "22222222-2222-2222-2222-222222222222";

const setup = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  client.setQueryData(harnessEnvironmentKey(ENV), {
    settings: { allow_production_scenarios: true, workspace_id: WORKSPACE },
  });
  const wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  wrapper.propTypes = { children: PropTypes.node };
  const { result } = renderHook(
    () => useUpdateWorkspaceProductionScenarios(ENV),
    { wrapper },
  );
  const allowed = () =>
    client.getQueryData(harnessEnvironmentKey(ENV)).settings
      .allow_production_scenarios;
  return { result, allowed };
};

describe("useUpdateWorkspaceProductionScenarios", () => {
  it("flips the cached setting at once and puts it back when the save fails", async () => {
    let fail;
    axios.put.mockReturnValue(new Promise((_, reject) => (fail = reject)));
    const { result, allowed } = setup();

    act(() =>
      result.current.mutate({
        workspaceId: WORKSPACE,
        allowProductionScenarios: false,
      }),
    );
    await waitFor(() => expect(allowed()).toBe(false));

    act(() => fail(new Error("nope")));
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(allowed()).toBe(true);
  });
});
