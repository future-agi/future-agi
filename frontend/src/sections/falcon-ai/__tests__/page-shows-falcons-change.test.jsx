// What Falcon changes shows on the page beside the chat: from the server's frame
// to the request of the page, with the real sidebar, socket hook and dataset page
// provider, and a fake WebSocket.
import React from "react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import {
  QueryClient,
  QueryClientProvider,
  useQuery,
} from "@tanstack/react-query";
import { act, render } from "@testing-library/react";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";
import DevelopDetailProvider from "src/sections/develop-detail/DevelopDetailProvider";
import { useDevelopDetailContext } from "src/sections/develop-detail/Context/DevelopDetailContext";
import useFalconStore from "../store/useFalconStore";
import FalconAISidebar from "../FalconAISidebar";
import { useRefreshShownData } from "../helpers/falconChanges";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/routes/hooks", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { accessToken: "mock-token" } }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "mock-ws" }),
}));
vi.mock("src/config-global", () => ({
  HOST_API: "http://localhost:8000",
  CURRENT_ENVIRONMENT: "local",
}));
vi.mock("../hooks/useFalconCatalog", () => ({ default: () => vi.fn() }));
vi.mock("../components/FalconAIHeader", () => ({ default: () => null }));
vi.mock("../components/MessageList", () => ({ default: () => null }));
vi.mock("../components/ChatInput", () => ({ default: () => null }));
vi.mock("../components/SkillPicker", () => ({ default: () => null }));

let socket;
class MockWebSocket {
  static CONNECTING = 0;
  static OPEN = 1;

  constructor() {
    this.readyState = MockWebSocket.OPEN;
    this.send = vi.fn();
    this.close = vi.fn();
    socket = this;
  }
}

// A table of AG Grid, as far as the page uses it.
const grid = () => {
  const stopped = new Set();
  const api = {
    editing: [],
    refreshServerSide: vi.fn(),
    getEditingCells: () => api.editing,
    addEventListener: (_type, fn) => stopped.add(fn),
    removeEventListener: (_type, fn) => stopped.delete(fn),
    endEdit: (next = []) => {
      api.editing = next;
      [...stopped].forEach((fn) => fn());
    },
  };
  return api;
};

const reads = vi.fn();
const Shown = ({ queryKey }) => {
  useQuery({
    queryKey,
    queryFn: ({ queryKey: [name] }) => {
      reads(name);
      return 1;
    },
    staleTime: Infinity,
  });
  return null;
};
Shown.propTypes = { queryKey: PropTypes.array };
const Layout = () => {
  useRefreshShownData();
  return null;
};
const DatasetTable = ({ api }) => {
  useDevelopDetailContext().setGridApi(api);
  return null;
};
DatasetTable.propTypes = { api: PropTypes.object };

const open = async (api = grid()) => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={["/dashboard/develop/ds-1"]}>
        <Layout />
        <FalconAISidebar />
        <Shown queryKey={["datasets", "list"]} />
        <Shown queryKey={["run-prompt-data", "col-1"]} />
        <Shown queryKey={["prompt-latest-version", "p-1"]} />
        <Routes>
          <Route
            path="/dashboard/develop/:dataset"
            element={
              <DevelopDetailProvider>
                <DatasetTable api={api} />
              </DevelopDetailProvider>
            }
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await pass(0);
  reads.mockClear();
  return api;
};
const pass = (ms) => act(() => vi.advanceTimersByTimeAsync(ms));
const done = (tool_name, data = {}) =>
  act(() =>
    socket.onmessage({
      data: JSON.stringify({
        type: "tool_call_result",
        data: {
          conversation_id: "c1",
          message_id: "a1",
          call_id: "tc_1",
          tool_name,
          status: "completed",
          ...data,
        },
      }),
    }),
  );

beforeEach(() => {
  vi.useFakeTimers();
  vi.stubGlobal("WebSocket", MockWebSocket);
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => ({
      ok: true,
      status: 200,
      json: async () => ({ ticket: "t".repeat(43) }),
    })),
  );
  sessionStorage.setItem(SS_KEY_USER_ID, "mock-user");
  useFalconStore.getState().resetAll();
  useFalconStore.getState().openSidebar();
  useFalconStore.getState().setCurrentConversation("c1");
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  sessionStorage.clear();
});

describe("the page beside the chat", () => {
  it("shows the rows Falcon has added", async () => {
    const api = await open();
    done("add_dataset_rows");
    await pass(1000);
    expect(api.refreshServerSide).toHaveBeenCalledTimes(1);
  });

  it("reads its lists again, and leaves what fills a form alone", async () => {
    await open();
    done("create_dataset");
    await pass(1000);
    expect(reads.mock.calls).toEqual([["datasets"]]);
  });

  it("reads once after several changes in a row", async () => {
    const api = await open();
    for (let i = 0; i < 4; i += 1) {
      done("update_dataset_cell");
      await pass(100);
    }
    await pass(1000);
    expect(api.refreshServerSide).toHaveBeenCalledTimes(1);
  });

  it("does not wait for the end of a long row of changes", async () => {
    const api = await open();
    for (let i = 0; i < 12; i += 1) {
      done("update_dataset_cell");
      await pass(400);
    }
    expect(api.refreshServerSide).toHaveBeenCalled();
  });

  it("reads nothing again after a tool that only reads", async () => {
    const api = await open();
    done("get_dataset");
    done("list_datasets");
    await pass(4000);
    expect(api.refreshServerSide).not.toHaveBeenCalled();
    expect(reads).not.toHaveBeenCalled();
  });

  it("shows a change that a chat left behind has made", async () => {
    const api = await open();
    done("add_dataset_rows", { conversation_id: "another-chat" });
    await pass(1000);
    expect(api.refreshServerSide).toHaveBeenCalledTimes(1);
  });

  it("waits until a cell is no longer being edited", async () => {
    const api = await open();
    api.editing = [{ rowIndex: 0 }];
    done("add_dataset_rows");
    await pass(1000);
    done("add_dataset_rows");
    await pass(1000);
    expect(api.refreshServerSide).not.toHaveBeenCalled();

    // Tab: the next cell is being edited.
    api.endEdit([{ rowIndex: 1 }]);
    await pass(100);
    expect(api.refreshServerSide).not.toHaveBeenCalled();

    api.endEdit();
    await pass(100);
    expect(api.refreshServerSide).toHaveBeenCalledTimes(1);
  });
});
