import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, waitFor } from "src/utils/test-utils";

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

import StepProjectMapping from "../StepProjectMapping";

describe("StepProjectMapping", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("reads list_project_ids under ['project-list'] without clobbering ['project-list-observe']", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const observeSeed = [
      { id: "p1", name: "Checkout", linked_agent: { id: "agent-1" } },
    ];
    queryClient.setQueryData(["project-list-observe"], observeSeed);

    mocks.get.mockResolvedValue({
      data: {
        status: true,
        result: {
          projects: [{ id: "p1", name: "Checkout", trace_type: "observe" }],
        },
      },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <StepProjectMapping
          data={{ langfuseProjects: [], selectedLangfuseProject: null }}
          onUpdate={vi.fn()}
          onNext={vi.fn()}
          onBack={vi.fn()}
        />
      </QueryClientProvider>,
    );

    await waitFor(() => expect(mocks.get).toHaveBeenCalledOnce());
    expect(mocks.get).toHaveBeenCalledWith(
      "/tracer/project/list_project_ids/",
      expect.objectContaining({ params: { project_type: "observe" } }),
    );
    expect(queryClient.getQueryData(["project-list-observe"])).toEqual(
      observeSeed,
    );
  });
});
