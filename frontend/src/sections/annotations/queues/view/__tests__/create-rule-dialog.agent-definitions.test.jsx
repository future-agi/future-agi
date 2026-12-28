import React, { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  fireEvent,
  render,
  screen,
  userEvent,
  waitFor,
} from "src/utils/test-utils";
import axios from "src/utils/axios";
import { RuleScopePicker } from "../create-rule-dialog";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: {
    agentDefinitions: { list: "/agent-definitions/" },
    dashboard: { metrics: "/dashboard/metrics/" },
    project: { listProjects: () => "/projects/" },
  },
}));

vi.mock("src/hooks/useDashboards", () => ({
  PROPERTY_CATALOG_REQUEST_TIMEOUT_MS: 9_000,
  isPropertyCatalogNotReadyError: () => false,
  usePropertyCatalog: () => ({
    error: null,
    legacyFallbackRequired: false,
    metrics: [],
  }),
}));

vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => ({ data: undefined }),
}));

vi.mock("src/sections/projects/LLMTracing/TraceFilterPanel", () => ({
  default: () => null,
  buildTraceFilterProperties: () => [],
}));

function Harness({ queue = {}, initialScope = { project_id: "" } }) {
  const [scope, setScope] = useState(initialScope);
  return (
    <RuleScopePicker
      sourceType="call_execution"
      scope={scope}
      setScope={setScope}
      queue={queue}
      onInteraction={vi.fn()}
    />
  );
}

function renderPicker(props = {}) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <Harness {...props} />
    </QueryClientProvider>,
  );
}

describe("RuleScopePicker agent definition pagination and search", () => {
  beforeEach(() => {
    axios.get.mockReset();
  });

  it("loads additional pages on listbox scroll and deduplicates overlapping agents", async () => {
    axios.get.mockImplementation((_url, { params }) => {
      if (params.page === 1) {
        return Promise.resolve({
          data: {
            results: [
              { id: "11111111-1111-4111-8111-111111111111", agent_name: "Agent 001" },
              { id: "22222222-2222-4222-8222-222222222222", agent_name: "Agent 100" },
            ],
            current_page: 1,
            total_pages: 2,
            next: "/agent-definitions/?page=2&limit=100",
          },
        });
      }
      return Promise.resolve({
        data: {
          results: [
            { id: "22222222-2222-4222-8222-222222222222", agent_name: "Agent 100" },
            { id: "33333333-3333-4333-8333-333333333333", agent_name: "Agent 101" },
          ],
          current_page: 2,
          total_pages: 2,
          next: null,
        },
      });
    });

    const user = userEvent.setup();
    renderPicker();

    await waitFor(() => {
      expect(axios.get).toHaveBeenCalledWith(
        "/agent-definitions/",
        expect.objectContaining({
          params: { page: 1, limit: 100, view: "options" },
        }),
      );
    });

    const input = screen.getByLabelText("Agent Definition");
    await user.click(input);

    const listbox = await screen.findByRole("listbox");
    expect(screen.getByText("Agent 001")).toBeInTheDocument();
    expect(screen.queryByText("Agent 101")).not.toBeInTheDocument();

    Object.defineProperty(listbox, "scrollHeight", {
      value: 500,
      configurable: true,
      writable: true,
    });
    Object.defineProperty(listbox, "clientHeight", {
      value: 200,
      configurable: true,
      writable: true,
    });
    Object.defineProperty(listbox, "scrollTop", {
      value: 300,
      configurable: true,
      writable: true,
    });
    fireEvent.scroll(listbox);

    expect(await screen.findByText("Agent 101")).toBeInTheDocument();
    expect(screen.getAllByText("Agent 100")).toHaveLength(1);
    expect(axios.get).toHaveBeenCalledWith(
      "/agent-definitions/",
      expect.objectContaining({
        params: { page: 2, limit: 100, view: "options" },
      }),
    );
  });

  it("queries server-side search and pins a selected UUID agent", async () => {
    const pinnedId = "44444444-4444-4444-8444-444444444444";
    axios.get.mockImplementation((_url, { params }) => {
      if (params.search === "Billing") {
        return Promise.resolve({
          data: {
            results: [
              {
                id: "55555555-5555-4555-8555-555555555555",
                agent_name: "Billing Bot 150",
              },
            ],
            current_page: 1,
            total_pages: 1,
            next: null,
          },
        });
      }
      return Promise.resolve({
        data: {
          results: [{ id: pinnedId, agent_name: "Pinned Agent 120" }],
          current_page: 1,
          total_pages: 2,
          next: "/agent-definitions/?page=2&limit=100",
        },
      });
    });

    const user = userEvent.setup();
    renderPicker({ initialScope: { project_id: pinnedId } });

    await waitFor(() => {
      expect(axios.get).toHaveBeenCalledWith(
        "/agent-definitions/",
        expect.objectContaining({
          params: {
            page: 1,
            limit: 100,
            view: "options",
            agent_definition_id: pinnedId,
          },
        }),
      );
    });

    const input = screen.getByLabelText("Agent Definition");
    await user.clear(input);
    await user.type(input, "Billing");

    expect(await screen.findByText("Billing Bot 150")).toBeInTheDocument();
    expect(axios.get).toHaveBeenCalledWith(
      "/agent-definitions/",
      expect.objectContaining({
        params: expect.objectContaining({
          page: 1,
          limit: 100,
          view: "options",
          search: "Billing",
        }),
      }),
    );
  });
});
