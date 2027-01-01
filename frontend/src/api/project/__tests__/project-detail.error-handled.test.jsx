import React from "react";
import PropTypes from "prop-types";
import { renderHook, waitFor } from "@testing-library/react";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";

// A caller that shows its own page for a project it can't read (the
// Insights hub's "unavailable" page) marks the read errorHandled, so the
// app's QueryCache onError (utils/queryErrorHandler) shows no toast.

const mocks = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: mocks,
  endpoints: {
    project: {
      projectExperimentDetail: (projectId) => `/tracer/project/${projectId}/`,
    },
  },
}));

import { useGetProjectDetails } from "../project-detail";

function renderDetail(options) {
  const onError = vi.fn();
  const queryClient = new QueryClient({
    queryCache: new QueryCache({ onError }),
    defaultOptions: { queries: { retry: 0 } },
  });
  function Wrapper({ children }) {
    return (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
  }
  Wrapper.propTypes = { children: PropTypes.node };
  const useRead = () => useGetProjectDetails("gone", true, false, options);
  const hook = renderHook(useRead, { wrapper: Wrapper });
  return { hook, onError };
}

afterEach(() => mocks.get.mockReset());

describe("a project read its caller reports itself", () => {
  it("marks the failed read handled, so no app-wide toast repeats it", async () => {
    mocks.get.mockRejectedValue({ statusCode: 404, message: "Not found" });
    const { hook, onError } = renderDetail({ errorHandled: true });
    await waitFor(() => expect(hook.result.current.isError).toBe(true));
    const [, query] = onError.mock.calls.at(-1);
    expect(query.options.meta).toEqual({ errorHandled: true });
  });

  it("leaves other readers' failures to the toast", async () => {
    mocks.get.mockRejectedValue({ statusCode: 404, message: "Not found" });
    const { hook, onError } = renderDetail();
    await waitFor(() => expect(hook.result.current.isError).toBe(true));
    const [, query] = onError.mock.calls.at(-1);
    expect(query.options.meta?.errorHandled).toBeUndefined();
  });
});
