import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import {
  act,
  render,
  screen,
  fireEvent,
  waitFor,
  within,
  cleanup,
} from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";
import React from "react";
import { Route, Routes } from "react-router-dom";
import userEvent from "@testing-library/user-event";
import ObserveTabBar from "../ObserveTabBar";
import CustomViewTab from "../CustomViewTab";
import { typingInto } from "../shortcutGuards";
import { ObserveHeaderContext } from "src/sections/project/context/ObserveHeaderContext";
import { setInsightsHubOverride } from "src/sections/insights-hub/insightsHubFlag";
import { setTopicsTabOverride } from "src/sections/topics/topicsTabFlag";
import { useTabStore } from "src/sections/projects/LLMTracing/tabStore";
import {
  commandScore,
  useCommandStore,
} from "src/sections/common/CommandPalette/commandRegistry";

// Creating a view needs edit rights on Observe projects in this workspace.
const workspace = vi.hoisted(() => ({
  currentWorkspaceId: "ws",
  currentWorkspaceRole: "workspace_member",
  isReady: true,
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org", isReady: true }),
}));

const mockCreateSavedView = vi.fn();
const mockUpdateSavedView = vi.fn();
let mockSavedViewsList = [];
// Features the deployment's license or plan denies.
const capabilities = vi.hoisted(() => ({ denied: new Set() }));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureDenied: (feature) => capabilities.denied.has(feature),
}));
vi.mock("src/api/project/saved-views", () => ({
  useGetWorkspaceSavedViews: () => ({ data: undefined }),
  useRefreshSavedViews: () => vi.fn(),
  classifySavedViewError: () => ({ kind: "unavailable_record" }),
  resolveExpectedRevision: vi.fn(),
  useGetSavedViews: () => ({ data: { custom_views: mockSavedViewsList } }),
  useCreateSavedView: () => ({ mutate: mockCreateSavedView }),
  useUpdateSavedView: () => ({ mutate: mockUpdateSavedView }),
  useDeleteSavedView: () => ({ mutate: vi.fn() }),
  useReorderSavedViews: () => ({ mutate: vi.fn() }),
  // Mirror of the real helper (the factory replaces the whole module).
  getOwnViewNames: (views, userId) =>
    (views ?? [])
      .filter((v) => userId && String(v.created_by?.id) === String(userId))
      .map((v) => v.name),
}));

const renderWithCtx = ({
  getViewConfig = () => ({}),
  activeTab = "traces",
  selectedTab,
  projectSource,
  projectName,
  canSaveView,
  onTabChange = () => {},
  // Mount the bar on "/" only, as Observe's route does, so leaving unmounts it.
  routed = false,
} = {}) => {
  // resolveTabType reads selectedTab from the URL (not getTabType).
  window.history.pushState(
    {},
    "Test page",
    selectedTab ? `/?selectedTab=${selectedTab}` : "/",
  );
  const bar = (
    <ObserveTabBar
      projectId="p1"
      activeTab={activeTab}
      onTabChange={onTabChange}
      projectSource={projectSource}
      projectName={projectName}
      canSaveView={canSaveView}
    />
  );
  return render(
    <ObserveHeaderContext.Provider
      value={{
        headerConfig: {},
        setHeaderConfig: () => {},
        activeViewConfig: null,
        setActiveViewConfig: () => {},
        registerGetViewConfig: () => {},
        getViewConfig,
      }}
    >
      {routed ? (
        <Routes>
          <Route path="/" element={bar} />
          <Route path="*" element={<div>Another page</div>} />
        </Routes>
      ) : (
        bar
      )}
    </ObserveHeaderContext.Provider>,
  );
};

const clickCreateViewButton = () => {
  const btn = document.querySelector("[data-create-view-btn]");
  if (!btn) throw new Error("data-create-view-btn not found");
  fireEvent.click(btn);
};

const typeAndSubmit = async (name) => {
  const input = await screen.findByRole("textbox");
  fireEvent.change(input, { target: { value: name } });
  const saveBtn = screen.getByRole("button", { name: /save|create/i });
  fireEvent.click(saveBtn);
};

describe("ObserveTabBar — Annotation scores", () => {
  const command = () =>
    (
      useCommandStore.getState().sources["observe-annotation-scores"] ?? []
    ).find((entry) => entry.id === "go.annotation-scores");

  it("is found in the search of commands, by its earlier name too", () => {
    const onTabChange = vi.fn();
    const { unmount } = renderWithCtx({ onTabChange, projectName: "Shop" });
    expect(command()).toMatchObject({
      label: "Go to Annotation scores",
      hint: "Shop",
    });
    for (const words of ["annotation scores", "score analytics", "feedback"])
      expect(commandScore(command(), words)).toBeGreaterThan(0);
    command().run();
    expect(onTabChange).toHaveBeenCalledWith("score-analytics");
    unmount();
    expect(command()).toBeUndefined();
  });

  it("is not offered where the project has no such tab", () => {
    renderWithCtx({ projectSource: "simulator" });
    expect(command()).toBeUndefined();
  });

  it("brings the open tab into view", () => {
    const seen = [];
    Element.prototype.scrollIntoView = function scrollIntoView() {
      seen.push(this.getAttribute("aria-label"));
    };
    try {
      renderWithCtx({ activeTab: "score-analytics" });
      expect(seen).toEqual(["Annotation scores"]);
    } finally {
      delete Element.prototype.scrollIntoView;
    }
  });
});

describe("ObserveTabBar — Query integration", () => {
  beforeEach(() => {
    mockSavedViewsList = [];
    capabilities.denied = new Set();
  });

  it.each([undefined, "simulator"])(
    "keeps Query visible for %s projects without shifting saved-view shortcuts",
    (projectSource) => {
      setInsightsHubOverride(false);
      try {
        const onTabChange = vi.fn();
        mockSavedViewsList = [
          { id: "saved", name: "Saved traces", tab_type: "traces" },
        ];
        renderWithCtx({ projectSource, onTabChange });
        fireEvent.click(screen.getByRole("tab", { name: /^Query/ }));
        expect(onTabChange).toHaveBeenLastCalledWith("query");
        onTabChange.mockClear();
        fireEvent.keyDown(document, { key: "2" });
        if (projectSource === "simulator") {
          expect(onTabChange).not.toHaveBeenCalled();
          expect(screen.queryByRole("tab", { name: /^Sessions/ })).toBeNull();
          expect(screen.queryByRole("tab", { name: /^Users/ })).toBeNull();
          expect(screen.queryByRole("tab", { name: /^Insights/ })).toBeNull();
        } else {
          expect(onTabChange).toHaveBeenLastCalledWith("sessions");
          expect(screen.getByRole("tab", { name: /^Users/ })).toBeVisible();
        }
        onTabChange.mockClear();
        fireEvent.keyDown(document, { key: "a" });
        if (projectSource === "simulator") {
          expect(onTabChange).not.toHaveBeenCalled();
        } else {
          expect(onTabChange).toHaveBeenLastCalledWith("insights");
        }
        fireEvent.keyDown(document, { key: "4" });
        expect(onTabChange).toHaveBeenLastCalledWith("view-saved");
      } finally {
        setInsightsHubOverride(null);
      }
    },
  );

  it("does not create a trace-list saved view from the SQL tab", () => {
    renderWithCtx({ activeTab: "query" });
    expect(document.querySelector("[data-create-view-btn]")).toBeNull();
  });
});

describe("ObserveTabBar — workspace roles", () => {
  beforeEach(() => {
    // This person's own view.
    mockSavedViewsList = [
      {
        id: "saved",
        name: "Saved traces",
        tab_type: "traces",
        is_owner: true,
        can_edit: true,
        can_delete: true,
      },
    ];
  });
  afterEach(() => {
    workspace.currentWorkspaceRole = "workspace_member";
    mockSavedViewsList = [];
  });

  it.each(["Viewer", "workspace_viewer", null])(
    "keeps saved views readable without offering Create view for role %s",
    (role) => {
      workspace.currentWorkspaceRole = role;
      renderWithCtx();
      expect(screen.getByText("Saved traces")).toBeVisible();
      expect(document.querySelector("[data-create-view-btn]")).toBeNull();
    },
  );

  // The server refuses a Viewer every change of a saved view, their own
  // included (futureagi/tracer/tests/test_viewer_saved_view_writes.py).
  const closeView = () =>
    screen.queryByRole("button", { name: "Delete Saved traces" });
  const openMenu = () => {
    useTabStore.setState({ contextMenuAnchor: null });
    fireEvent.contextMenu(screen.getByText("Saved traces"));
    return useTabStore.getState().contextMenuAnchor;
  };

  it.each(["Viewer", "workspace_viewer"])(
    "opens a saved view, without closing, renaming or moving it, for role %s",
    (role) => {
      workspace.currentWorkspaceRole = role;
      const onTabChange = vi.fn();
      renderWithCtx({ onTabChange });
      expect(closeView()).toBeNull();
      expect(openMenu()).toBeNull();
      expect(
        document.querySelector('[aria-roledescription="sortable"]'),
      ).toBeNull();
      fireEvent.click(screen.getByText("Saved traces"));
      expect(onTabChange).toHaveBeenCalledWith("view-saved");
    },
  );

  it.each(["workspace_member", "workspace_admin", "Member"])(
    "closes, renames and moves a saved view for role %s",
    (role) => {
      workspace.currentWorkspaceRole = role;
      renderWithCtx();
      expect(closeView()).toBeInTheDocument();
      expect(openMenu()).toMatchObject({ viewId: "saved" });
      expect(
        document.querySelector('[aria-roledescription="sortable"]'),
      ).not.toBeNull();
    },
  );

  it("shows no tab for the trace drawer's display, which is no list view", () => {
    mockSavedViewsList = [
      ...mockSavedViewsList,
      {
        id: "drawer",
        name: "Default trace drawer view",
        tab_type: "trace_drawer",
      },
    ];
    renderWithCtx();
    expect(screen.getByText("Saved traces")).toBeVisible();
    expect(screen.queryByText("Default trace drawer view")).toBeNull();
  });

  it.each(["workspace_member", "workspace_admin"])(
    "offers Create view to role %s",
    (role) => {
      workspace.currentWorkspaceRole = role;
      renderWithCtx();
      expect(document.querySelector("[data-create-view-btn]")).not.toBeNull();
    },
  );
});

describe("ObserveTabBar — Save View snapshots current filters", () => {
  beforeEach(() => {
    mockCreateSavedView.mockReset();
    mockSavedViewsList = [];
  });

  it("passes ctx.getViewConfig() output as config in createSavedView", async () => {
    const snapshot = {
      filters: [
        {
          column_id: "status",
          filter_config: {
            filter_type: "text",
            filter_op: "equals",
            filter_value: "ERROR",
          },
        },
      ],
      display: { viewMode: "grid" },
    };
    renderWithCtx({ getViewConfig: () => snapshot });

    clickCreateViewButton();
    await typeAndSubmit("t1");

    await waitFor(() => expect(mockCreateSavedView).toHaveBeenCalled());
    const payload = mockCreateSavedView.mock.calls[0][0];
    expect(payload.config).toEqual(snapshot);
    expect(payload.tab_type).toBe("traces");
    expect(payload.name).toBe("t1");
    expect(payload.project_id).toBe("p1");
  });

  it("falls back to {} when getViewConfig returns null", async () => {
    renderWithCtx({ getViewConfig: () => null });

    clickCreateViewButton();
    await typeAndSubmit("t2");

    await waitFor(() => expect(mockCreateSavedView).toHaveBeenCalled());
    expect(mockCreateSavedView.mock.calls[0][0].config).toEqual({});
  });
});

describe("ObserveTabBar — resolveTabType", () => {
  beforeEach(() => {
    mockCreateSavedView.mockReset();
    mockSavedViewsList = [];
  });

  it("saves tab_type 'traces' when selectedTab is not 'spans'", async () => {
    renderWithCtx({ activeTab: "traces" });
    clickCreateViewButton();
    await typeAndSubmit("t");
    await waitFor(() => expect(mockCreateSavedView).toHaveBeenCalled());
    expect(mockCreateSavedView.mock.calls[0][0].tab_type).toBe("traces");
  });

  it("saves tab_type 'spans' when selectedTab is 'spans' in the URL", async () => {
    renderWithCtx({ activeTab: "spans", selectedTab: "spans" });
    clickCreateViewButton();
    await typeAndSubmit("s");
    await waitFor(() => expect(mockCreateSavedView).toHaveBeenCalled());
    expect(mockCreateSavedView.mock.calls[0][0].tab_type).toBe("spans");
  });

  it("forces tab_type to 'users' when activeTab is 'users'", async () => {
    renderWithCtx({ activeTab: "users" });
    clickCreateViewButton();
    await typeAndSubmit("u");
    await waitFor(() => expect(mockCreateSavedView).toHaveBeenCalled());
    expect(mockCreateSavedView.mock.calls[0][0].tab_type).toBe("users");
  });

  it("forces tab_type to 'sessions' when activeTab is 'sessions'", async () => {
    renderWithCtx({ activeTab: "sessions" });
    clickCreateViewButton();
    await typeAndSubmit("ss");
    await waitFor(() => expect(mockCreateSavedView).toHaveBeenCalled());
    expect(mockCreateSavedView.mock.calls[0][0].tab_type).toBe("sessions");
  });

  it("inherits the current view's tab_type when activeTab is 'view-<id>'", async () => {
    mockSavedViewsList = [
      { id: "abc", name: "my-spans-view", tab_type: "spans" },
    ];
    renderWithCtx({ activeTab: "view-abc" });
    clickCreateViewButton();
    await typeAndSubmit("copy");
    await waitFor(() => expect(mockCreateSavedView).toHaveBeenCalled());
    expect(mockCreateSavedView.mock.calls[0][0].tab_type).toBe("spans");
  });

  it("offers no Create view on a page without a list, like Ask", () => {
    renderWithCtx({ activeTab: "sessions", canSaveView: false });
    expect(document.querySelector("[data-create-view-btn]")).toBeNull();
  });
});

// Insights is Enterprise: on a deployment without it (e.g. open source) the
// tab carries a lock and still opens, onto the gate its page shows.
describe("ObserveTabBar — Insights tab", () => {
  beforeEach(() => {
    mockSavedViewsList = [];
    capabilities.denied = new Set();
    setInsightsHubOverride(false);
  });

  afterEach(() => {
    cleanup();
    setInsightsHubOverride(null);
  });

  // By role and name: with the insightsHub flag on, the "Insights" link-out
  // beside it shows the same text.
  const insightsTab = () =>
    screen.getByRole("tab", { name: /^Insights(, Enterprise feature)?$/ });

  it("locks the Insights tab when the deployment doesn't include it", () => {
    capabilities.denied = new Set(["insights"]);
    const onTabChange = vi.fn();
    renderWithCtx({ onTabChange });
    expect(
      within(insightsTab()).getByRole("img", { name: "Enterprise feature" }),
    ).toBeInTheDocument();
    fireEvent.click(insightsTab());
    expect(onTabChange).toHaveBeenCalledWith("insights");
    // Named by the tab, not by its tooltip ("Enterprise feature · Press 4").
    expect(
      screen.getByRole("tab", { name: "Insights, Enterprise feature" }),
    ).toBe(insightsTab());
  });

  it("does not reset the active Insights URL on click or shortcut", () => {
    const onTabChange = vi.fn();
    renderWithCtx({ activeTab: "insights", onTabChange });
    fireEvent.click(insightsTab());
    fireEvent.keyDown(document, { key: "a" });
    expect(onTabChange).not.toHaveBeenCalled();
    expect(document.querySelector("[data-create-view-btn]")).toBeNull();
  });

  it("does not leave Query while typing the Insights shortcut", () => {
    const onTabChange = vi.fn();
    renderWithCtx({ activeTab: "query", onTabChange });
    const input = document.createElement("textarea");
    document.body.appendChild(input);
    try {
      input.focus();
      fireEvent.keyDown(input, { key: "a" });
      expect(onTabChange).not.toHaveBeenCalled();
    } finally {
      input.remove();
    }
    fireEvent.keyDown(document, { key: "a" });
    expect(onTabChange).toHaveBeenCalledWith("insights");
  });

  it("shows no lock when Insights is allowed", () => {
    renderWithCtx();
    expect(
      within(insightsTab()).queryByRole("img", { name: "Enterprise feature" }),
    ).toBeNull();
  });
});

// With the insightsHub flag on, "Insights ↗" opens the project in the hub,
// the only home of Insights then: the bar drops its own Insights tab.
describe("ObserveTabBar — Insights hub link-out", () => {
  const hubLink = () =>
    screen.queryByRole("link", { name: "Open in Insights hub" });

  beforeEach(() => {
    mockSavedViewsList = [];
    capabilities.denied = new Set();
    setTopicsTabOverride(false);
  });

  afterEach(() => {
    // Unmount first, so no mounted flag listener updates state outside act().
    cleanup();
    setInsightsHubOverride(null);
    setTopicsTabOverride(null);
  });

  it("is hidden while the flag is off", () => {
    setInsightsHubOverride(false);
    renderWithCtx();
    expect(hubLink()).toBeNull();
    expect(document.querySelector("[data-insights-hub-link]")).toBeNull();
  });

  it("opens this project's Reports in the hub when the flag is on", () => {
    setInsightsHubOverride(true);
    renderWithCtx();
    expect(hubLink()).toHaveAttribute("href", "/dashboard/insights/p1/reports");
    expect(within(hubLink()).getByText("Insights")).toBeInTheDocument();
  });

  // One place for Insights: the link is the bar's only "Insights".
  it("drops the bar's own Insights tab, leaving the link", () => {
    setInsightsHubOverride(true);
    renderWithCtx();
    expect(screen.queryByRole("tab", { name: /^Insights/ })).toBeNull();
    expect(screen.getAllByText("Insights")).toHaveLength(1);
    expect(within(hubLink()).getByText("Insights")).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Trace" })).toBeInTheDocument();
  });

  it("keeps the bar's own Insights tab while the flag is off", () => {
    setInsightsHubOverride(false);
    renderWithCtx();
    expect(screen.getByRole("tab", { name: "Insights" })).toBeInTheDocument();
    expect(hubLink()).toBeNull();
  });

  it("is marked when Reports is denied", () => {
    setInsightsHubOverride(true);
    capabilities.denied = new Set(["insights"]);
    renderWithCtx();
    expect(screen.queryByRole("tab", { name: /^Insights/ })).toBeNull();
    expect(hubLink()).toBeNull();
    const locked = screen.getByRole("link", {
      name: "Open in Insights hub, Enterprise feature",
    });
    expect(locked).toHaveAttribute("href", "/dashboard/insights/p1/reports");
    expect(
      within(locked).getByRole("img", { name: "Enterprise feature" }),
    ).toBeInTheDocument();
  });

  it("is not marked when only Instant eval is denied", () => {
    setInsightsHubOverride(true);
    capabilities.denied = new Set(["instant_eval"]);
    renderWithCtx();
    expect(hubLink()).toHaveAttribute("href", "/dashboard/insights/p1/reports");
  });

  // Voice projects have Reports in the hub too (the Insights tab here stays
  // hidden for them), so the link opens Reports, marked only when Insights is
  // denied.
  it("opens a voice project's Reports in the hub", () => {
    setInsightsHubOverride(true);
    renderWithCtx({ projectSource: "simulator" });
    expect(hubLink()).toHaveAttribute("href", "/dashboard/insights/p1/reports");
  });

  it("is marked for a voice project when Insights is denied", () => {
    setInsightsHubOverride(true);
    capabilities.denied = new Set(["insights"]);
    renderWithCtx({ projectSource: "simulator" });
    expect(hubLink()).toBeNull();
    expect(
      screen.getByRole("link", {
        name: "Open in Insights hub, Enterprise feature",
      }),
    ).toHaveAttribute("href", "/dashboard/insights/p1/reports");
  });

  it("is not marked for a voice project when only Instant eval is denied", () => {
    setInsightsHubOverride(true);
    capabilities.denied = new Set(["instant_eval"]);
    renderWithCtx({ projectSource: "simulator" });
    expect(hubLink()).toHaveAttribute("href", "/dashboard/insights/p1/reports");
  });
});

// With topicsTab on too, the hub opens a project on Topics, which reads
// Insights reports, so the link's mark follows the Insights capability.
describe("ObserveTabBar — Insights hub link-out with Topics on", () => {
  const LOCKED = "Open in Insights hub, Enterprise feature";

  beforeEach(() => {
    mockSavedViewsList = [];
    capabilities.denied = new Set();
    setInsightsHubOverride(true);
    setTopicsTabOverride(true);
  });

  afterEach(() => {
    cleanup();
    setInsightsHubOverride(null);
    setTopicsTabOverride(null);
  });

  it("opens this project's Topics in the hub", () => {
    renderWithCtx();
    expect(
      screen.getByRole("link", { name: "Open in Insights hub" }),
    ).toHaveAttribute("href", "/dashboard/insights/p1/topics");
  });

  it("is marked when Insights is denied", () => {
    capabilities.denied = new Set(["insights"]);
    renderWithCtx();
    expect(screen.getByRole("link", { name: LOCKED })).toHaveAttribute(
      "href",
      "/dashboard/insights/p1/topics",
    );
  });

  it("is not marked when only Instant eval is denied", () => {
    capabilities.denied = new Set(["instant_eval"]);
    renderWithCtx();
    expect(
      screen.getByRole("link", { name: "Open in Insights hub" }),
    ).toHaveAttribute("href", "/dashboard/insights/p1/topics");
  });

  // Voice projects have every hub tab, so the link opens their Topics,
  // marked by the Insights capability like any project's.
  it("opens a voice project's Topics", () => {
    renderWithCtx({ projectSource: "simulator" });
    expect(
      screen.getByRole("link", { name: "Open in Insights hub" }),
    ).toHaveAttribute("href", "/dashboard/insights/p1/topics");
  });

  it("is marked for a voice project when Insights is denied", () => {
    capabilities.denied = new Set(["insights"]);
    renderWithCtx({ projectSource: "simulator" });
    expect(screen.getByRole("link", { name: LOCKED })).toHaveAttribute(
      "href",
      "/dashboard/insights/p1/topics",
    );
  });
});

// With both flags on, the link-out's tooltip names the project and its hub
// tabs, and T opens Topics where the project has it.
describe("ObserveTabBar — Insights hub tooltip and T shortcut", () => {
  const hubLink = () => document.querySelector("[data-insights-hub-link]");
  const tooltipOf = async (element) => {
    fireEvent.mouseOver(element);
    return (await screen.findByRole("tooltip")).textContent;
  };
  const press = (key, target = document) => fireEvent.keyDown(target, { key });

  beforeEach(() => {
    mockSavedViewsList = [];
    capabilities.denied = new Set();
  });

  afterEach(() => {
    cleanup();
    setInsightsHubOverride(null);
    setTopicsTabOverride(null);
  });

  it("names the project and its tabs, with the T hint, when Topics is on", async () => {
    setInsightsHubOverride(true);
    setTopicsTabOverride(true);
    renderWithCtx({ projectName: "Support bot" });
    expect(await tooltipOf(hubLink())).toBe(
      "Opens the Insights hub for Support bot: Topics, Ask and Insights tabs · Press T",
    );
  });

  it("says this project when the name is not known", async () => {
    setInsightsHubOverride(true);
    setTopicsTabOverride(true);
    renderWithCtx();
    expect(await tooltipOf(hubLink())).toBe(
      "Opens the Insights hub for this project: Topics, Ask and Insights tabs · Press T",
    );
  });

  it("names Topics, Ask and Insights, with the T hint, for a voice project", async () => {
    setInsightsHubOverride(true);
    setTopicsTabOverride(true);
    renderWithCtx({ projectSource: "simulator", projectName: "Concierge" });
    expect(await tooltipOf(hubLink())).toBe(
      "Opens the Insights hub for Concierge: Topics, Ask and Insights tabs · Press T",
    );
  });

  it("keeps the marked tooltip's Enterprise prefix", async () => {
    setInsightsHubOverride(true);
    setTopicsTabOverride(true);
    capabilities.denied = new Set(["insights"]);
    renderWithCtx({ projectName: "Support bot" });
    expect(await tooltipOf(hubLink())).toBe(
      "Enterprise feature · Opens the Insights hub for Support bot: Topics, Ask and Insights tabs · Press T",
    );
  });

  it("keeps the old tooltip while the topicsTab flag is off", async () => {
    setInsightsHubOverride(true);
    setTopicsTabOverride(false);
    renderWithCtx({ projectName: "Support bot" });
    expect(await tooltipOf(hubLink())).toBe("Open in Insights hub");
  });

  it.each(["t", "T"])("opens this project's Topics on %s", (key) => {
    setInsightsHubOverride(true);
    setTopicsTabOverride(true);
    const onTabChange = vi.fn();
    renderWithCtx({ onTabChange });
    press(key);
    expect(window.location.pathname).toBe("/dashboard/insights/p1/topics");
    expect(onTabChange).not.toHaveBeenCalled();
  });

  it.each([
    ["the insightsHub flag is off", { hub: false, topics: true }],
    ["the topicsTab flag is off", { hub: true, topics: false }],
  ])("does nothing on T when %s", (_label, { hub, topics }) => {
    setInsightsHubOverride(hub);
    setTopicsTabOverride(topics);
    const onTabChange = vi.fn();
    renderWithCtx({ onTabChange });
    press("t");
    expect(window.location.pathname).toBe("/");
    expect(onTabChange).not.toHaveBeenCalled();
  });

  it("opens a voice project's Topics on T", () => {
    setInsightsHubOverride(true);
    setTopicsTabOverride(true);
    const onTabChange = vi.fn();
    renderWithCtx({ projectSource: "simulator", onTabChange });
    press("t");
    expect(window.location.pathname).toBe("/dashboard/insights/p1/topics");
    expect(onTabChange).not.toHaveBeenCalled();
  });

  it.each([
    ["an input", "<input />"],
    ["a textarea", "<textarea></textarea>"],
    ["an editable element", '<div contenteditable="true" tabindex="0"></div>'],
    ["a select", "<select><option>One</option></select>"],
    ["a textbox role", '<div role="textbox" tabindex="0"></div>'],
  ])("does not take T typed into %s", (_label, html) => {
    setInsightsHubOverride(true);
    setTopicsTabOverride(true);
    renderWithCtx();
    const host = document.createElement("div");
    host.innerHTML = html;
    document.body.appendChild(host);
    const field = host.firstElementChild;
    try {
      field.focus();
      press("t", field);
      expect(window.location.pathname).toBe("/");
    } finally {
      host.remove();
    }
  });

  // Each is followed by a plain T on the same target, which does open Topics.
  it.each([
    ["a held key's repeat", { repeat: true }],
    ["an IME composition", { isComposing: true }],
    ["an IME composition reported as key code 229", { keyCode: 229 }],
    ["Ctrl+T", { ctrlKey: true }],
    ["Cmd+T", { metaKey: true }],
    ["Alt+T", { altKey: true }],
  ])("does not take %s as T", (_label, init) => {
    setInsightsHubOverride(true);
    setTopicsTabOverride(true);
    const onTabChange = vi.fn();
    renderWithCtx({ onTabChange });
    fireEvent.keyDown(document.body, { key: "t", ...init });
    expect(window.location.pathname).toBe("/");
    fireEvent.keyDown(document.body, { key: "t" });
    expect(window.location.pathname).toBe("/dashboard/insights/p1/topics");
    expect(onTabChange).not.toHaveBeenCalled();
  });

  it("does not take T while the Save view popover holds focus", async () => {
    setInsightsHubOverride(true);
    setTopicsTabOverride(true);
    renderWithCtx();
    // Focused first, so closing the popover hands focus back to it.
    document.querySelector("[data-create-view-btn]").focus();
    clickCreateViewButton();
    const input = await screen.findByRole("textbox");
    const popover = input.closest(".MuiPopover-root");
    expect(popover).not.toBeNull();
    fireEvent.change(input, { target: { value: "Draft view" } });
    const cancel = screen.getByRole("button", { name: "Cancel" });
    cancel.focus();
    press("t", cancel);
    expect(window.location.pathname).toBe("/");
    expect(screen.getByRole("textbox")).toHaveValue("Draft view");

    // Closed, the popover no longer holds T.
    fireEvent.click(cancel);
    await waitFor(() => expect(popover).not.toBeInTheDocument());
    press("t");
    expect(window.location.pathname).toBe("/dashboard/insights/p1/topics");
  });

  it("stops taking T when a flag turns off while it is mounted", () => {
    setInsightsHubOverride(true);
    setTopicsTabOverride(true);
    renderWithCtx();
    act(() => setTopicsTabOverride(false));
    const entries = window.history.length;
    press("t");
    expect(window.location.pathname).toBe("/");
    expect(window.history.length).toBe(entries);
  });

  it("takes T no more once it has left Observe", () => {
    setInsightsHubOverride(true);
    setTopicsTabOverride(true);
    renderWithCtx({ routed: true });
    press("t");
    expect(window.location.pathname).toBe("/dashboard/insights/p1/topics");
    // The bar unmounted with Observe's route.
    expect(screen.getByText("Another page")).toBeInTheDocument();
    expect(document.querySelector("[data-insights-hub-link]")).toBeNull();
    const entries = window.history.length;
    press("t");
    expect(window.location.pathname).toBe("/dashboard/insights/p1/topics");
    expect(window.history.length).toBe(entries);
  });

  // With the hub the only home of Insights, A opens its Reports there.
  it.each(["a", "A"])(
    "opens this project's Reports in the hub on %s",
    (key) => {
      setInsightsHubOverride(true);
      setTopicsTabOverride(true);
      const onTabChange = vi.fn();
      renderWithCtx({ onTabChange });
      press(key);
      expect(window.location.pathname).toBe("/dashboard/insights/p1/reports");
      expect(onTabChange).not.toHaveBeenCalled();
    },
  );

  it("does not take A typed into a field or held down", () => {
    setInsightsHubOverride(true);
    const onTabChange = vi.fn();
    renderWithCtx({ onTabChange });
    const input = document.createElement("textarea");
    document.body.appendChild(input);
    try {
      input.focus();
      press("a", input);
      expect(window.location.pathname).toBe("/");
    } finally {
      input.remove();
    }
    fireEvent.keyDown(document.body, { key: "a", repeat: true });
    expect(window.location.pathname).toBe("/");
    expect(onTabChange).not.toHaveBeenCalled();
  });
});

describe("typingInto, the guard of the tab shortcuts", () => {
  const hosts = [];
  const el = (html) => {
    const host = document.createElement("div");
    host.innerHTML = html;
    document.body.appendChild(host);
    hosts.push(host);
    return host.firstElementChild;
  };

  afterEach(() => {
    while (hosts.length) hosts.pop().remove();
  });

  it("skips fields, editable elements and open menus", () => {
    expect(typingInto(el("<input />"))).toBe(true);
    expect(typingInto(el('<div contenteditable="true">x</div>'))).toBe(true);
    expect(typingInto(el('<ul role="menu"><li>x</li></ul>'))).toBe(true);
    // A menu item, inside an MUI menu's list, while type-ahead is on.
    const menu = el('<ul role="listbox"><li tabindex="0">Insights</li></ul>');
    expect(typingInto(menu.querySelector("li"))).toBe(true);
  });

  it("lets a key on the page itself through", () => {
    expect(typingInto(el("<button>Tab</button>"))).toBe(false);
    expect(typingInto(document.body)).toBe(false);
    expect(typingInto(null)).toBe(false);
  });
});

describe("ObserveTabBar — more views than fit", () => {
  const views = ["Refunds", "Slow turns", "High cost"].map((name, i) => ({
    id: `v${i}`,
    name,
    tab_type: "traces",
  }));
  // jsdom has no layout: the views' strip is 100px wide, its tabs `width`.
  const tabsAre = (width) => {
    vi.spyOn(Element.prototype, "clientWidth", "get").mockReturnValue(100);
    vi.spyOn(Element.prototype, "scrollWidth", "get").mockReturnValue(width);
  };
  beforeEach(() => {
    mockSavedViewsList = views;
  });
  afterEach(() => {
    vi.restoreAllMocks();
    mockSavedViewsList = [];
  });

  it("lists every view where their tabs don't fit, and opens the chosen one", async () => {
    tabsAre(300);
    const onTabChange = vi.fn();
    renderWithCtx({ activeTab: "view-v0", onTabChange });

    fireEvent.click(screen.getByRole("button", { name: "All 3 views" }));
    const menu = await screen.findByRole("menu", { name: "Views" });
    const items = within(menu).getAllByRole("menuitem");
    expect(items.map((item) => item.textContent)).toEqual([
      "Refunds",
      "Slow turns",
      "High cost",
    ]);
    fireEvent.click(items[2]);
    expect(onTabChange).toHaveBeenLastCalledWith("view-v2");
  });

  it("shows no list where the tabs fit", () => {
    tabsAre(100);
    renderWithCtx();
    expect(screen.queryByRole("button", { name: "All 3 views" })).toBeNull();
  });
});

describe("ObserveTabBar — bulk selection toolbar wrapping", () => {
  it("wraps the toolbar row instead of painting the selection bar over fixed tabs", () => {
    const { container } = renderWithCtx({ activeTab: "traces" });

    const bar = container.querySelector("[data-observe-tab-bar]");
    const tabsGroup = container.querySelector("[data-observe-tabs-group]");
    const toolbarGroup = container.querySelector(
      "[data-observe-toolbar-group]",
    );
    const slot = container.querySelector("#observe-toolbar-slot");

    expect(bar).toBeInTheDocument();
    expect(window.getComputedStyle(bar).flexWrap).toBe("wrap");
    expect(window.getComputedStyle(tabsGroup).maxWidth).toBe("100%");
    expect(window.getComputedStyle(toolbarGroup).flexWrap).toBe("wrap");
    expect(window.getComputedStyle(toolbarGroup).marginLeft).toBe("auto");
    expect(window.getComputedStyle(slot).flexWrap).toBe("wrap");
  });

  it("gives the toolbar the room the tabs leave, or a whole line of its own", () => {
    const { container } = renderWithCtx({ activeTab: "traces" });
    // jsdom has no layout: the grow factor of the generated rule.
    const grow = (selector) =>
      parseInt(rulesOf(container.querySelector(selector)).base.flex, 10);
    expect(grow("[data-observe-toolbar-group]")).toBeGreaterThan(
      grow("[data-observe-tabs-group]"),
    );
    expect(grow("#observe-toolbar-slot")).toBe(1);
  });
});

describe("ObserveTabBar — saveAsNewRequested handling", () => {
  beforeEach(() => {
    mockSavedViewsList = [];
    capabilities.denied = new Set();
    workspace.currentWorkspaceRole = "workspace_member";
    useTabStore.setState({ saveAsNewRequested: false });
  });

  afterEach(() => {
    cleanup();
  });

  it("drops a stale saveAsNewRequested flag present before mount without opening the popover", () => {
    useTabStore.setState({ saveAsNewRequested: true });

    renderWithCtx({ activeTab: "traces", canSaveView: true });

    expect(screen.queryByText("Save a view")).not.toBeInTheDocument();
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
    expect(useTabStore.getState().saveAsNewRequested).toBe(false);
  });

  it("opens the Save view popover when requestSaveAsNew fires while mounted", async () => {
    renderWithCtx({ activeTab: "traces", canSaveView: true });

    act(() => {
      useTabStore.getState().requestSaveAsNew();
    });

    expect(await screen.findByText("Save a view")).toBeInTheDocument();
    expect(await screen.findByRole("textbox")).toBeInTheDocument();
    expect(useTabStore.getState().saveAsNewRequested).toBe(false);
  });
});

describe("ObserveTabBar — inline rename with keyboard DnD sensor", () => {
  beforeEach(() => {
    mockUpdateSavedView.mockReset();
    capabilities.denied = new Set();
    workspace.currentWorkspaceRole = "workspace_member";
    mockSavedViewsList = [
      {
        id: "v1",
        name: "Refunds",
        tab_type: "traces",
        can_edit: true,
        can_delete: true,
        is_owner: true,
        visibility: "personal",
        revision: 4,
      },
    ];
    useTabStore.setState({ editingTabId: null });
  });

  afterEach(() => {
    useTabStore.setState({ editingTabId: null });
    cleanup();
  });

  it("keeps spaces when renaming a saved view inline inside the sortable tab bar", async () => {
    const user = userEvent.setup();
    renderWithCtx({ activeTab: "view-v1" });

    const tab = screen.getByRole("tab", { name: /Refunds/ });
    expect(tab.closest('[aria-roledescription="sortable"]')).not.toBeNull();

    act(() => {
      useTabStore.getState().startRenaming("v1");
    });

    const input = await screen.findByRole("textbox");
    expect(input.closest('[aria-roledescription="sortable"]')).toBeNull();

    await user.clear(input);
    await user.type(input, "All open refund cases");
    expect(input).toHaveValue("All open refund cases");

    await user.keyboard("{Enter}");

    expect(mockUpdateSavedView).toHaveBeenCalledWith(
      {
        id: "v1",
        name: "All open refund cases",
        expected_revision: 4,
      },
      expect.any(Object),
    );
    expect(useTabStore.getState().editingTabId).toBeNull();
  });

  it("stops rename keydown events from bubbling to draggable ancestors and cancels on Escape", async () => {
    const user = userEvent.setup();
    const onParentKeyDown = vi.fn();
    const onRenameSubmit = vi.fn();
    const onRenameCancel = vi.fn();

    render(
      <div
        role="tablist"
        aria-label="Saved views"
        tabIndex={-1}
        onKeyDown={onParentKeyDown}
      >
        <CustomViewTab
          view={mockSavedViewsList[0]}
          isActive
          isRenaming
          onClick={vi.fn()}
          onRenameSubmit={onRenameSubmit}
          onRenameCancel={onRenameCancel}
        />
      </div>,
    );

    const input = screen.getByRole("textbox");
    await user.clear(input);
    await user.type(input, "one two");
    expect(input).toHaveValue("one two");
    expect(onParentKeyDown).not.toHaveBeenCalled();

    await user.keyboard("{Escape}");
    expect(onRenameCancel).toHaveBeenCalledTimes(1);
    expect(onRenameSubmit).not.toHaveBeenCalled();
    expect(onParentKeyDown).not.toHaveBeenCalled();
  });
});
