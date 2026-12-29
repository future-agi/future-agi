import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import axios from "src/utils/axios";
import { annotationQueueEndpoints } from "src/api/annotation-queues/annotation-queues";
import TraceDetailDrawerV2 from "../TraceDetailDrawerV2";

const mocks = vi.hoisted(() => ({
  canEdit: true,
  headerProps: vi.fn(),
  spanPaneProps: vi.fn(),
  addTagsRendered: vi.fn(),
  createView: vi.fn(),
  updateView: vi.fn(),
  span: {},
}));

// The role in the current workspace, read from the organization and workspace
// contexts, which this test does not mount.
vi.mock("src/sections/project/useObserveProjectPermissions", () => ({
  default: () => ({ canEdit: mocks.canEdit, canDelete: false }),
}));

vi.mock("src/api/project/saved-views", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetSavedViews: () => ({ data: undefined }),
  useCreateSavedView: () => ({ mutate: mocks.createView }),
  useUpdateSavedView: () => ({ mutate: mocks.updateView }),
}));
vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => ({
    isLoading: false,
    data: {
      trace: { id: "trace-1", tags: [] },
      observation_spans: [
        {
          observation_span: {
            id: "span-1",
            trace: "trace-1",
            name: "chat_completion",
            observation_type: "llm",
            start_time: "2026-10-14T11:08:13Z",
            ...mocks.span,
          },
          children: [],
        },
      ],
    },
  }),
}));
vi.mock("src/api/shared-links", async (importOriginal) => ({
  ...(await importOriginal()),
  useSharedIssueTrace: () => ({ isLoading: false, data: undefined }),
}));
vi.mock(
  "src/api/annotation-labels/annotation-labels",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useInfiniteAnnotationLabelsList: () => ({ data: { results: [] } }),
  }),
);
vi.mock("src/sections/annotations/labels/create-label-drawer", () => ({
  default: () => null,
}));
vi.mock("../DrawerHeader", () => ({
  default: (props) => {
    mocks.headerProps(props);
    return null;
  },
}));
vi.mock("../AddTagsPopover", () => ({
  default: (props) => {
    mocks.addTagsRendered(props);
    return null;
  },
}));
vi.mock("../SpanDetailPane", () => ({
  default: (props) => {
    mocks.spanPaneProps(props);
    return null;
  },
}));

const openAs = (role) => {
  render(
    <AuthContext.Provider
      value={{ user: { id: "u" }, authenticated: Boolean(role), role }}
    >
      <TraceDetailDrawerV2
        traceId="trace-1"
        open
        onClose={vi.fn()}
        projectId="project-1"
      />
    </AuthContext.Provider>,
  );
};
const openActions = () => {
  const anchor = document.createElement("button");
  document.body.appendChild(anchor);
  act(() => {
    mocks.spanPaneProps.mock.lastCall[0].onAction("_open", anchor);
  });
  return screen.getByRole("menu");
};
const item = (menu, name) => within(menu).getByRole("menuitem", { name });

beforeEach(() => {
  Element.prototype.scrollIntoView = vi.fn();
  vi.spyOn(axios, "post").mockResolvedValue({ data: { result: {} } });
  axios.post.mockClear();
  mocks.canEdit = true;
  mocks.span = {};
  mocks.headerProps.mockClear();
  mocks.spanPaneProps.mockClear();
  mocks.addTagsRendered.mockClear();
  mocks.createView.mockClear();
});

const WRITES = [
  ["Move to dataset", "move traces to a dataset"],
  ["Iterate in prompt workbench", "create prompts"],
  ["Iterate in agent playground", "create agents"],
  ["Add Tags", "add tags"],
  ["Add to annotation queue", "add to an annotation queue"],
];
const reason = (action) =>
  `Viewers can't ${action}. Ask a workspace admin for Member access.`;

describe("the trace window for a Viewer", () => {
  it.each(["Viewer", "workspace_viewer", "Operator", "workspace_operator"])(
    "lists the actions that write switched off, with the reason (%s)",
    (role) => {
      openAs(role);
      const menu = openActions();

      for (const [name, action] of WRITES) {
        const entry = item(menu, name);
        expect(entry).toHaveAttribute("aria-disabled", "true");
        expect(entry).toHaveAttribute("title", reason(action));
        fireEvent.click(entry);
      }
      // Nothing opened and nothing was sent; the menu is still there.
      expect(screen.getByRole("menu")).toBe(menu);
      expect(axios.post).not.toHaveBeenCalled();
      expect(item(menu, "Annotate")).not.toHaveAttribute("aria-disabled");
    },
  );

  it("still opens the prompt a span was made with", () => {
    mocks.span = { prompt_template_id: "prompt-1" };
    openAs("Viewer");

    const entry = item(openActions(), "Iterate in prompt workbench");
    expect(entry).not.toHaveAttribute("aria-disabled");
    fireEvent.click(entry);
    expect(window.location.pathname).toBe(
      "/dashboard/workbench/create/prompt-1",
    );
    expect(axios.post).not.toHaveBeenCalled();
    window.history.pushState({}, "", "/");
  });

  it.each([
    ["Viewer", true],
    ["workspace_member", false],
  ])(
    "edits no tags when either role source says Viewer (role %s, canEdit %s)",
    (role, canEdit) => {
      mocks.canEdit = canEdit;
      openAs(role);

      expect(mocks.spanPaneProps.mock.lastCall[0].canEdit).toBe(false);
      expect(mocks.addTagsRendered).not.toHaveBeenCalled();
      const menu = openActions();
      for (const [name] of WRITES)
        expect(item(menu, name)).toHaveAttribute("aria-disabled", "true");
      // The menu is not the only way to these: the handler refuses them too.
      const { onAction } = mocks.spanPaneProps.mock.lastCall[0];
      act(() => onAction("playground"));
      act(() => onAction("workbench"));
      expect(axios.post).not.toHaveBeenCalled();
    },
  );

  // The dialog shows a link made earlier and asks for no new one.
  it("still opens the share dialog", () => {
    openAs("workspace_viewer");
    expect(mocks.headerProps.mock.lastCall[0].onShare).toEqual(
      expect.any(Function),
    );
  });

  it("switches off Create new view and Share with project", () => {
    openAs("workspace_viewer");
    const why = reason("save or share views");

    const plus = screen.getByRole("button", { name: "Create new view" });
    expect(plus).toHaveAttribute("aria-disabled", "true");
    expect(plus).toHaveAttribute("title", why);
    fireEvent.click(plus);
    expect(document.querySelector(".MuiPopover-root")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Display" }));
    const share = screen.getByRole("button", { name: "Share with project" });
    expect(share).toHaveAttribute("aria-disabled", "true");
    expect(share).toHaveAttribute("title", why);
    fireEvent.click(share);
    expect(mocks.createView).not.toHaveBeenCalled();
  });
});

describe("the trace window for somebody who may write", () => {
  // Without a role in the account, the role in the workspace decides.
  it.each([
    "Owner",
    "Admin",
    "Member",
    "workspace_admin",
    "workspace_member",
    undefined,
  ])("keeps every action on (role %s)", async (role) => {
    openAs(role);
    expect(mocks.headerProps.mock.lastCall[0].onShare).toEqual(
      expect.any(Function),
    );
    expect(mocks.spanPaneProps.mock.lastCall[0].canEdit).toBe(true);
    expect(mocks.addTagsRendered).toHaveBeenCalled();
    const menu = openActions();
    expect(item(menu, "Annotate")).toBeInTheDocument();
    for (const [name] of WRITES)
      expect(item(menu, name)).not.toHaveAttribute("aria-disabled");
    fireEvent.click(item(menu, "Iterate in agent playground"));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
  });

  it("shares the display; Create new view is off for everyone here", () => {
    openAs("workspace_member");

    // Not a matter of the role: the drawer creates no list-page views.
    const plus = screen.getByRole("button", { name: "Create new view" });
    expect(plus).toHaveAttribute("aria-disabled", "true");
    expect(plus).toHaveAttribute("title", "Not available in this release");

    fireEvent.click(screen.getByRole("button", { name: "Display" }));
    fireEvent.click(screen.getByRole("button", { name: "Share with project" }));
    expect(mocks.createView).toHaveBeenCalledTimes(1);
  });
});

// "Add label" opens a drawer that asks for the default queue at once, which
// the server refuses a Viewer.
describe("adding a label from the Annotate panel", () => {
  // As the for-source route answers
  // (futureagi/model_hub/tests/test_annotation_queues_ch_sources.py).
  const defaultQueue = {
    queue: {
      id: "35e2cd47-8c35-4b75-92e5-7e9db42de420",
      name: "Default - hand-support",
      instructions: "",
      is_default: true,
    },
    item: null,
    labels: [
      {
        id: "0b7fb9b6-19a5-4f1e-8df0-3a0f0c3a1d01",
        name: "Quality",
        type: "text",
        settings: { placeholder: "", min_length: 0, max_length: 500 },
        description: "",
        allow_notes: false,
        required: false,
        order: 0,
      },
    ],
    existing_scores: {},
    existing_notes: "",
    existing_label_notes: {},
    span_notes: [],
    span_notes_source_id: null,
  };
  const openPanel = async (role, queues) => {
    vi.spyOn(axios, "get").mockImplementation(async (url) => {
      if (url === annotationQueueEndpoints.forSource)
        return { data: { status: true, result: queues } };
      throw new Error(`Not part of this test: ${url}`);
    });
    openAs(role);
    fireEvent.click(item(openActions(), "Annotate"));
    await screen.findByText(
      queues.length ? "Default - hand-support" : "No labels assigned yet",
    );
  };
  const addLabel = () => screen.queryByRole("button", { name: /^add label$/i });

  afterEach(() => axios.get.mockRestore());

  it.each([
    ["Viewer", []],
    ["workspace_viewer", [defaultQueue]],
  ])("is switched off for a %s, with the reason", async (role, queues) => {
    await openPanel(role, queues);

    expect(addLabel()).toBeDisabled();
    expect(screen.getByLabelText(reason("add labels"))).toBeInTheDocument();
    fireEvent.click(addLabel());
    expect(axios.post).not.toHaveBeenCalled();
  });

  it.each([
    ["Member", []],
    ["workspace_member", [defaultQueue]],
    [undefined, [defaultQueue]],
  ])("asks for the default queue for role %s", async (role, queues) => {
    await openPanel(role, queues);
    expect(addLabel()).toBeEnabled();
    expect(axios.post).not.toHaveBeenCalled();
    axios.post.mockResolvedValue({
      data: { result: { queue: { id: defaultQueue.queue.id }, labels: [] } },
    });

    fireEvent.click(addLabel());
    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        annotationQueueEndpoints.getOrCreateDefault,
        { project_id: "project-1" },
      ),
    );
  });
});
