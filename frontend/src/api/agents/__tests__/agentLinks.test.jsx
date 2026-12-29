import PropTypes from "prop-types";
import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import { useConnectAgent } from "../agentConnect";
import {
  useEnvironmentObservability,
  useLinkObserveProject,
} from "../agentDetail";

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn() },
}));

const PROJECT = ["project-detail", "project-1"];
const ENVIRONMENTS = ["harness-environments-for-project", "project-1"];

function renderWithClient(hook) {
  const client = new QueryClient();
  client.setQueryData(PROJECT, { linked_agent: null });
  client.setQueryData(ENVIRONMENTS, []);
  const Wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  Wrapper.propTypes = { children: PropTypes.node };
  return { client, ...renderHook(hook, { wrapper: Wrapper }) };
}

beforeEach(() => {
  axios.post.mockReset().mockResolvedValue({ data: { id: "agent-1" } });
  axios.put.mockReset().mockResolvedValue({ data: {} });
});

describe("a project's record and environments", () => {
  it.each([
    ["an agent is connected from its code", () => useConnectAgent(), {}],
    [
      "an agent's page links it to a project",
      () => useLinkObserveProject("agent-1"),
      { projectId: "project-1" },
    ],
    [
      "an environment's page links its agent to a project",
      () => useEnvironmentObservability("environment-1", "agent-1"),
      { projectId: "project-1" },
    ],
  ])("are read again once %s", async (_when, hook, input) => {
    const { client, result } = renderWithClient(hook);
    expect(client.getQueryState(PROJECT).isInvalidated).toBe(false);

    await act(() => result.current.mutateAsync(input));

    expect(client.getQueryState(PROJECT).isInvalidated).toBe(true);
    expect(client.getQueryState(ENVIRONMENTS).isInvalidated).toBe(true);
  });
});
