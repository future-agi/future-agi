import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const mocks = vi.hoisted(() => ({ get: vi.fn(), delete: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: mocks,
  endpoints: {
    integrations: {
      connections: {
        repositories: (id) => `/integrations/connections/${id}/repositories/`,
        branches: (id, repo) =>
          `/integrations/connections/${id}/repositories/${repo}/branches/`,
        delete: (id) => `/integrations/connections/${id}/`,
      },
    },
  },
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

import {
  integrationKeys,
  useDeleteConnection,
  useSourceBranches,
  useSourceRepositories,
} from "../index";

const OLD_ID = "143e41cd-d0b3-4648-bcfb-ff9d430e34d4";
const LIVE_ID = "9d7081aa-9fb9-4b4b-8cba-596e6ed9a811";

function setup() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retryDelay: 0 } },
  });
  function Wrapper({ children }) {
    return React.createElement(
      QueryClientProvider,
      { client: queryClient },
      children,
    );
  }
  Wrapper.propTypes = { children: PropTypes.node };
  return { queryClient, Wrapper };
}

describe("GitHub source queries", () => {
  beforeEach(() => {
    mocks.get.mockReset();
    mocks.delete.mockReset();
  });

  it("does not retry a repositories request that returns 404", async () => {
    mocks.get.mockRejectedValue({ response: { status: 404 } });
    const { Wrapper } = setup();

    const { result } = renderHook(() => useSourceRepositories(OLD_ID, ""), {
      wrapper: Wrapper,
    });

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(mocks.get).toHaveBeenCalledTimes(1);
  });

  it("does not refetch repositories when the window regains focus", async () => {
    mocks.get.mockResolvedValue({ data: { result: { repositories: [] } } });
    const { Wrapper } = setup();

    const { result } = renderHook(
      () => useSourceRepositories(LIVE_ID, "", { staleTime: 0 }),
      {
        wrapper: Wrapper,
      },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    mocks.get.mockClear();

    await act(async () => {
      window.dispatchEvent(new Event("focus"));
      document.dispatchEvent(new Event("visibilitychange"));
    });

    expect(mocks.get).not.toHaveBeenCalled();
  });

  it("waits while the connection is refreshing", () => {
    mocks.get.mockResolvedValue({ data: {} });
    const { Wrapper } = setup();

    renderHook(() => useSourceRepositories(OLD_ID, "", { enabled: false }), {
      wrapper: Wrapper,
    });

    expect(mocks.get).not.toHaveBeenCalled();
  });

  it("does not load branches before a repository is picked", () => {
    mocks.get.mockResolvedValue({ data: {} });
    const { Wrapper } = setup();

    renderHook(() => useSourceBranches(LIVE_ID, undefined, { enabled: true }), {
      wrapper: Wrapper,
    });

    expect(mocks.get).not.toHaveBeenCalled();
  });

  it("drops the cached repositories of a deleted connection only", async () => {
    mocks.delete.mockResolvedValue({ data: {} });
    const { queryClient, Wrapper } = setup();
    const oldKey = [...integrationKeys.all, "source-repositories", OLD_ID, ""];
    const liveKey = [
      ...integrationKeys.all,
      "source-repositories",
      LIVE_ID,
      "",
    ];
    queryClient.setQueryData(oldKey, { data: {} });
    queryClient.setQueryData(liveKey, { data: {} });

    const { result } = renderHook(() => useDeleteConnection(), {
      wrapper: Wrapper,
    });
    await act(async () => {
      await result.current.mutateAsync(OLD_ID);
    });

    expect(queryClient.getQueryData(oldKey)).toBeUndefined();
    expect(queryClient.getQueryData(liveKey)).toBeDefined();
  });
});
