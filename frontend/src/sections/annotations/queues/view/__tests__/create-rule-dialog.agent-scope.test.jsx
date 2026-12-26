import React, { useState } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import { RuleScopePicker } from "../create-rule-dialog";

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: vi.fn(),
    },
  };
});

function renderPicker({ queue = {}, initialScope = { project_id: "" } } = {}) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  function Harness() {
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
  return render(
    <QueryClientProvider client={queryClient}>
      <Harness />
    </QueryClientProvider>,
  );
}

describe("RuleScopePicker agent definition server search and pinning", () => {
  beforeEach(() => {
    axios.get.mockReset();
  });

  it("queries server-side with search so older agents beyond the initial 100 can be selected", async () => {
    axios.get.mockImplementation((url, { params } = {}) => {
      if (url === endpoints.agentDefinitions.list) {
        if (params?.search === "Legacy Agent A") {
          return Promise.resolve({
            data: {
              results: [{ id: "agent-oldest-101", agent_name: "Legacy Agent A" }],
            },
          });
        }
        return Promise.resolve({
          data: {
            results: [{ id: "agent-recent-1", agent_name: "Recent Agent 1" }],
          },
        });
      }
      return Promise.resolve({ data: {} });
    });

    renderPicker();

    const input = await screen.findByLabelText("Agent Definition");
    await waitFor(() => {
      expect(axios.get).toHaveBeenCalledWith(endpoints.agentDefinitions.list, {
        params: { limit: 100 },
      });
    });

    fireEvent.mouseDown(input);
    fireEvent.change(input, { target: { value: "Legacy Agent A" } });

    await waitFor(() => {
      expect(axios.get).toHaveBeenCalledWith(endpoints.agentDefinitions.list, {
        params: { limit: 100, search: "Legacy Agent A" },
      });
    });

    const option = await screen.findByRole("option", {
      name: "Legacy Agent A",
    });
    fireEvent.click(option);

    expect(input).toHaveValue("Legacy Agent A");
  });

  it("pins the queue-locked agent_definition_id so an older bound agent renders in the locked field", async () => {
    axios.get.mockImplementation((url, { params } = {}) => {
      if (url === endpoints.agentDefinitions.list) {
        if (params?.agent_definition_id === "agent-oldest-101") {
          return Promise.resolve({
            data: {
              results: [
                { id: "agent-oldest-101", agent_name: "Legacy Agent A" },
                { id: "agent-recent-1", agent_name: "Recent Agent 1" },
              ],
            },
          });
        }
        return Promise.resolve({
          data: {
            results: [{ id: "agent-recent-1", agent_name: "Recent Agent 1" }],
          },
        });
      }
      return Promise.resolve({ data: {} });
    });

    renderPicker({
      queue: {
        agent_definition: { id: "agent-oldest-101", agent_name: "Legacy Agent A" },
        agent_definition_id: "agent-oldest-101",
      },
    });

    const input = await screen.findByLabelText("Agent Definition");
    await waitFor(() => {
      expect(axios.get).toHaveBeenCalledWith(endpoints.agentDefinitions.list, {
        params: { limit: 100, agent_definition_id: "agent-oldest-101" },
      });
    });
    await waitFor(() => {
      expect(input).toHaveValue("Legacy Agent A");
    });
    expect(input).toBeDisabled();
  });
});
