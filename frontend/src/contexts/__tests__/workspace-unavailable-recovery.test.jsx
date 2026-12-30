/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  QueryClient,
  QueryClientProvider,
  useQuery,
} from "@tanstack/react-query";
import {
  act,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";

const h = vi.hoisted(() => ({
  auth: null,
  axios: { defaults: { headers: { common: {} } }, get: vi.fn() },
}));
vi.mock("src/utils/axios", () => ({
  default: h.axios,
  endpoints: {
    auth: { me: "/accounts/user-info/" },
    develop: { runPrompt: { promptLabels: "/prompt-labels/" } },
  },
}));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/auth/hooks", () => ({ useAuthContext: () => h.auth }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-a" }),
}));

import { useGetPromptLabels } from "src/api/prompt/prompt-labels";
import axios from "src/utils/axios";
import {
  useWorkspace,
  WorkspaceProvider,
  writeSessionWorkspace,
} from "../WorkspaceContext";
import {
  useWorkspaceUnavailableRecovery,
  WORKSPACE_UNAVAILABLE_EVENT,
} from "../useWorkspaceUnavailableRecovery";

const userOn = (workspaceId) => ({
  id: "user-1",
  organization: { id: "org-a" },
  default_workspace_id: workspaceId,
});
const workspaceHeader = () => h.axios.defaults.headers.common["X-Workspace-Id"];
const loseWorkspace = () =>
  act(() => {
    window.dispatchEvent(
      new CustomEvent(WORKSPACE_UNAVAILABLE_EVENT, {
        detail: { workspaceId: "ws-a", organizationId: "org-a" },
      }),
    );
  });

let client;
const withClient = ({ children }) => (
  <QueryClientProvider client={client}>{children}</QueryClientProvider>
);

beforeEach(() => {
  sessionStorage.clear();
  h.axios.get.mockReset();
  h.axios.defaults.headers.common = {
    "X-Organization-Id": "org-a",
    "X-Workspace-Id": "ws-a",
  };
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
});

describe("useWorkspaceUnavailableRecovery", () => {
  const clearWorkspace = () => {
    delete h.axios.defaults.headers.common["X-Workspace-Id"];
  };
  const mountRecovery = (applyUserWorkspace, wrapper) =>
    renderHook(
      () =>
        useWorkspaceUnavailableRecovery({
          authenticated: true,
          userId: "user-1",
          organizationId: "org-a",
          clearWorkspace,
          applyUserWorkspace,
        }),
      { wrapper },
    );

  it.each([
    ["the landing workspace", async () => ({ data: userOn("ws-b") })],
    [
      "no workspace, when the landing read fails",
      async () => {
        throw new Error("offline");
      },
    ],
  ])("empties the cache before it applies %s", async (_name, readLanding) => {
    h.axios.get.mockImplementation(readLanding);
    client.setQueryData(["agents"], "ws-a");
    client.setQueryData(["deployment-info"], "cloud");
    const cachedAtApply = [];
    mountRecovery(() => {
      cachedAtApply.push(client.getQueryData(["agents"]));
    }, withClient);

    loseWorkspace();

    await waitFor(() => expect(cachedAtApply).toEqual([undefined]));
    expect(client.getQueryState(["agents"])).toBeUndefined();
    // The router shows the splash screen while this one loads.
    expect(client.getQueryData(["deployment-info"])).toBe("cloud");
  });

  it("keeps the cache when another workspace was chosen", async () => {
    let answer;
    h.axios.get.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    client.setQueryData(["agents"], "ws-c");
    const applyUserWorkspace = vi.fn();
    mountRecovery(applyUserWorkspace, withClient);

    loseWorkspace();
    h.axios.defaults.headers.common["X-Workspace-Id"] = "ws-c";
    await act(async () => answer({ data: userOn("ws-b") }));

    expect(applyUserWorkspace).not.toHaveBeenCalled();
    expect(client.getQueryData(["agents"])).toBe("ws-c");
  });

  it("recovers without a query client", async () => {
    h.axios.get.mockResolvedValue({ data: userOn("ws-b") });
    const applyUserWorkspace = vi.fn();
    mountRecovery(applyUserWorkspace);

    loseWorkspace();

    await waitFor(() =>
      expect(applyUserWorkspace).toHaveBeenCalledWith(userOn("ws-b"), "org-a"),
    );
    expect(applyUserWorkspace).toHaveBeenCalledTimes(1);
  });
});

describe("open screens after the workspace is lost", () => {
  it("never show the lost workspace's data in the new one", async () => {
    h.auth = { authenticated: true, loading: false, user: userOn("ws-a") };
    sessionStorage.setItem("organizationId", "org-a");
    writeSessionWorkspace({ id: "ws-a", orgId: "org-a" });
    // Every list answers with the workspace its request named.
    h.axios.get.mockImplementation(async (url) => {
      if (url === "/accounts/user-info/") return { data: userOn("ws-b") };
      const name = workspaceHeader() ?? "none";
      return { data: { name, next: null, results: [{ id: name, name }] } };
    });

    const shown = [];
    const Labels = () => {
      const { currentWorkspaceId } = useWorkspace();
      const label = useGetPromptLabels().data?.[0].name;
      shown.push([currentWorkspaceId, label]);
      return <p>labels {label}</p>;
    };
    // Neither its key nor its render names a workspace.
    const Agents = () => {
      const { data } = useQuery({
        queryKey: ["agents"],
        queryFn: () => axios.get("/agents/").then((res) => res.data.name),
        staleTime: Infinity,
      });
      return <p>agents {data}</p>;
    };
    render(
      <WorkspaceProvider>
        <Labels />
        <Agents />
      </WorkspaceProvider>,
      { wrapper: withClient },
    );
    expect(await screen.findByText("labels ws-a")).toBeInTheDocument();
    expect(await screen.findByText("agents ws-a")).toBeInTheDocument();

    loseWorkspace();

    expect(await screen.findByText("labels ws-b")).toBeInTheDocument();
    expect(await screen.findByText("agents ws-b")).toBeInTheDocument();
    expect(workspaceHeader()).toBe("ws-b");
    const inLanding = shown.filter(([workspaceId]) => workspaceId === "ws-b");
    expect(new Set(inLanding.map(([, label]) => label))).toEqual(
      new Set([undefined, "ws-b"]),
    );
  });
});
