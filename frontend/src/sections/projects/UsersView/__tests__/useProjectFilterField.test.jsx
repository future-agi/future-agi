import React from "react";
import PropTypes from "prop-types";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get },
  endpoints: {
    project: {
      listProjects: () => "/tracer/project/list_project_ids/",
    },
  },
}));

import useProjectFilterField from "../useProjectFilterField";

const createWrapper = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const QueryWrapper = ({ children }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  QueryWrapper.propTypes = { children: PropTypes.node };
  return QueryWrapper;
};

describe("useProjectFilterField", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("builds the complete Project picker from one list_project_ids read", async () => {
    mocks.get.mockResolvedValue({
      data: {
        status: true,
        result: {
          projects: [
            { id: "project-1", name: "Project One" },
            { id: "project-2", name: "Project Two" },
          ],
        },
      },
    });

    const { result } = renderHook(() => useProjectFilterField(), {
      wrapper: createWrapper(),
    });

    await waitFor(() => expect(result.current?.choices).toHaveLength(2));
    expect(result.current).toEqual({
      id: "project_id",
      name: "Project",
      category: "system",
      type: "string",
      choices: [
        { value: "project-1", label: "Project One" },
        { value: "project-2", label: "Project Two" },
      ],
    });
    expect(mocks.get).toHaveBeenCalledOnce();
    expect(mocks.get).toHaveBeenCalledWith(
      "/tracer/project/list_project_ids/",
      expect.objectContaining({
        params: { project_type: "observe" },
        signal: expect.any(AbortSignal),
      }),
    );
  });

  it("does not load or publish the Project field when disabled", () => {
    const { result } = renderHook(
      () => useProjectFilterField({ enabled: false }),
      { wrapper: createWrapper() },
    );

    expect(result.current).toBeNull();
    expect(mocks.get).not.toHaveBeenCalled();
  });
});
