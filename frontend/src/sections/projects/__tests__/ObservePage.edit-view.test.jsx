import React, { useEffect } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Route, Routes } from "react-router-dom";
import axios, { endpoints } from "src/utils/axios";
import {
  act,
  fireEvent,
  renderWithRouter,
  screen,
  waitFor,
} from "src/utils/test-utils";
import ObserveHeaderProvider from "src/sections/project/context/ObserveHeaderContextProvider";
import { useObserveHeader } from "src/sections/project/context/ObserveHeaderContext";
import { resetTabStore, useTabStore } from "../LLMTracing/tabStore";

// The real menu and window, without the tab bar around them.
vi.mock("src/components/observe-tabs", async () => {
  const modal = await import("src/components/observe-tabs/ViewConfigModal");
  const menu = await import("src/components/observe-tabs/TabContextMenu");
  return {
    ObserveTabBar: () => <div>observe tab bar</div>,
    ViewConfigModal: modal.default,
    TabContextMenu: menu.default,
  };
});

vi.mock("../ObserveHeader", () => ({
  default: () => <div>observe header</div>,
}));

vi.mock("../LLMTracing/states", () => ({
  resetTraceGridStore: vi.fn(),
  useLLMTracingStore: {
    getState: () => ({
      resetStates: vi.fn(),
      initUrlState_traceDetailDrawerOpen: vi.fn(),
      initUrlState_spanDetailDrawerOpen: vi.fn(),
    }),
  },
}));

vi.mock("../SessionsView/ReplaySessions/store", () => ({
  resetReplaySessionsStore: vi.fn(),
  resetSessionsGridStore: vi.fn(),
}));

vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => ({ data: undefined }),
}));

vi.mock("../ReplayDrawer/ReplayDrawer", () => ({
  default: () => <div>replay drawer</div>,
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: { id: "8e1d2c3b-4a59-4687-90ab-cdef01234567" },
  }),
}));

import ObservePage from "../ObservePage";

const PROJECT_ID = "2f9d6a10-7c1b-4f7e-8a55-3b7c9e0d1f22";
const OWNER = {
  id: "8e1d2c3b-4a59-4687-90ab-cdef01234567",
  name: "Owner",
  email: "owner@example.com",
};

const textFilter = (columnId, value) => ({
  column_id: columnId,
  filter_config: {
    filter_type: "text",
    filter_op: "equals",
    filter_value: value,
  },
});

// Rows as SavedViewListSerializer sends them
// (futureagi/tracer/serializers/saved_view.py).
const savedView = (id, name, position, config) => ({
  id,
  name,
  tab_type: "traces",
  visibility: "project",
  position,
  icon: null,
  config,
  can_edit: true,
  revision: 1,
  created_by: OWNER,
  created_at: "2026-12-01T10:00:00Z",
  updated_at: "2026-12-02T10:00:00Z",
});
const EDITED = savedView(
  "5b0c0f7e-3f0a-4c55-9a52-0d2f6a1b7c11",
  "Failed checkouts",
  1,
  {
    display: {
      viewMode: "graph",
      cellHeight: "Tall",
      dateFilter: {
        dateFilter: ["2026-11-24 00:00:00", "2026-12-01 23:59:59"],
        dateOption: "7D",
      },
    },
    filters: [textFilter("status", "ERROR")],
    extra_filters: [textFilter("model", "gpt-4o")],
  },
);
const OTHER = savedView(
  "c3a1b2d4-5e6f-4a7b-8c9d-0e1f2a3b4c5d",
  "Other view",
  2,
  { display: { viewMode: "graph" }, filters: [], extra_filters: [] },
);

// What the page behind the window registers as its live settings.
const PAGE_CONFIG = {
  display: { cellHeight: "Short", showCompare: false },
  extra_filters: [],
};

const OpenPage = () => {
  const { registerGetViewConfig } = useObserveHeader();
  useEffect(() => {
    registerGetViewConfig(() => PAGE_CONFIG);
    return () => registerGetViewConfig(null);
  }, [registerGetViewConfig]);
  return <div>open page</div>;
};

// Opens `path`, right-clicks the edited view's tab, picks the edit item and
// saves. Returns the request the server gets.
const editViewFrom = async (path) => {
  renderWithRouter(
    <ObserveHeaderProvider>
      <Routes>
        <Route path="/dashboard/observe/:observeId" element={<ObservePage />}>
          <Route path="llm-tracing" element={<OpenPage />} />
          <Route path="sessions" element={<OpenPage />} />
        </Route>
      </Routes>
    </ObserveHeaderProvider>,
    { route: `/dashboard/observe/${PROJECT_ID}/${path}` },
  );
  act(() => {
    useTabStore.getState().openContextMenu(10, 10, EDITED.id);
  });
  fireEvent.click(await screen.findByText("Edit view & template"));
  const getsBeforeSave = axios.get.mock.calls.length;
  fireEvent.click(await screen.findByText("Save"));
  await waitFor(() => expect(axios.put).toHaveBeenCalledTimes(1));
  // The save reads the list again; wait for it so nothing runs past the test.
  await waitFor(() =>
    expect(axios.get.mock.calls.length).toBeGreaterThan(getsBeforeSave),
  );
  const [url, body] = axios.put.mock.calls[0];
  return { url, body };
};

describe("ObservePage: editing a saved view from its tab menu", () => {
  beforeEach(() => {
    resetTabStore();
    vi.spyOn(axios, "get").mockImplementation(async (url) => {
      if (url === endpoints.savedViews.detail(EDITED.id)) {
        return { data: { status: true, result: EDITED } };
      }
      if (url === endpoints.savedViews.detail(OTHER.id)) {
        return { data: { status: true, result: OTHER } };
      }
      return {
        data: {
          status: true,
          result: {
            default_tabs: [
              { key: "traces", label: "Traces", tab_type: "traces" },
              { key: "spans", label: "Spans", tab_type: "spans" },
              { key: "voice", label: "Voice", tab_type: "voice" },
            ],
            custom_views: [EDITED, OTHER],
          },
        },
      };
    });
    // SavedViewDetailSerializer: the list row plus project and updated_by.
    vi.spyOn(axios, "put").mockImplementation(async (_url, body) => ({
      data: {
        status: true,
        result: {
          ...EDITED,
          ...body,
          project: PROJECT_ID,
          updated_by: OWNER,
        },
      },
    }));
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it.each([
    ["the Traces tab", "llm-tracing?tab=traces&selectedTab=trace"],
    ["the Sessions tab", "sessions?tab=sessions"],
    ["another saved view", `llm-tracing?tab=view-${OTHER.id}`],
  ])("keeps the view's own settings when %s is open", async (_name, path) => {
    const { url, body } = await editViewFrom(path);
    expect(url).toBe(endpoints.savedViews.update(EDITED.id));
    expect(body).toEqual({
      name: EDITED.name,
      visibility: "project",
      expected_revision: EDITED.revision,
    });
    expect(body).not.toHaveProperty("config");
  });

  it("saves the page's live settings when the edited view is open", async () => {
    const { body } = await editViewFrom(`llm-tracing?tab=view-${EDITED.id}`);
    expect(body.config).toEqual(PAGE_CONFIG);
    expect(body.expected_revision).toBe(EDITED.revision);
  });
});
