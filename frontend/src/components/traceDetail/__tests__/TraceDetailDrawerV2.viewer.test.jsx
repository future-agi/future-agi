import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, within } from "src/utils/test-utils";
import axios from "src/utils/axios";

const mocks = vi.hoisted(() => ({
  canEdit: false,
  navigate: vi.fn(),
  span: {
    id: "span-1",
    trace: "trace-1",
    name: "chat_completion",
    observation_type: "llm",
    start_time: "2026-10-14T11:08:13Z",
  },
  headerProps: vi.fn(),
  spanPaneProps: vi.fn(),
  addTagsRendered: vi.fn(),
}));

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => mocks.navigate,
}));

vi.mock("src/sections/project/useObserveProjectPermissions", () => ({
  default: () => ({ canEdit: mocks.canEdit, canDelete: false }),
}));

vi.mock("src/api/project/saved-views", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetSavedViews: () => ({ data: undefined }),
  useCreateSavedView: () => ({ mutate: vi.fn() }),
  useUpdateSavedView: () => ({ mutate: vi.fn() }),
}));

vi.mock("../TraceDisplayPanel", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));

vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => ({
    isLoading: false,
    data: {
      trace: { id: "trace-1", tags: [] },
      observation_spans: [{ observation_span: mocks.span, children: [] }],
    },
  }),
}));

vi.mock("src/api/shared-links", async (importOriginal) => ({
  ...(await importOriginal()),
  useSharedIssueTrace: () => ({ isLoading: false, data: undefined }),
}));

vi.mock("../DrawerToolbar", () => ({ default: () => null }));
vi.mock("../DrawerHeader", () => ({
  default: (props) => {
    mocks.headerProps(props);
    return null;
  },
}));
vi.mock("../SpanDetailPane", () => ({
  default: (props) => {
    mocks.spanPaneProps(props);
    return null;
  },
}));
vi.mock("../AddTagsPopover", () => ({
  default: (props) => {
    mocks.addTagsRendered(props);
    return null;
  },
}));

import TraceDetailDrawerV2 from "../TraceDetailDrawerV2";

const renderDrawer = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <TraceDetailDrawerV2
        traceId="trace-1"
        open
        onClose={vi.fn()}
        projectId="project-1"
      />
    </QueryClientProvider>,
  );

describe("TraceDetailDrawerV2 viewer permissions", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
    mocks.canEdit = false;
    mocks.navigate.mockReset();
    mocks.headerProps.mockClear();
    mocks.spanPaneProps.mockClear();
    mocks.addTagsRendered.mockClear();
    mocks.span = {
      id: "span-1",
      trace: "trace-1",
      name: "chat_completion",
      observation_type: "llm",
      start_time: "2026-10-14T11:08:13Z",
    };
  });

  it("hides Share, Actions, and AddTagsPopover for a viewer on an LLM span without a saved prompt template", () => {
    const postSpy = vi.spyOn(axios, "post");
    renderDrawer();

    const header = mocks.headerProps.mock.lastCall[0];
    const pane = mocks.spanPaneProps.mock.lastCall[0];
    expect(header.onShare).toBeUndefined();
    expect(pane.onAction).toBeUndefined();
    expect(pane.canEdit).toBe(false);
    expect(mocks.addTagsRendered).not.toHaveBeenCalled();
    expect(postSpy).not.toHaveBeenCalled();
    postSpy.mockRestore();
  });

  it("exposes only Iterate in prompt workbench for a viewer on an LLM span with a prompt template", () => {
    const postSpy = vi.spyOn(axios, "post");
    mocks.span = {
      id: "span-1",
      trace: "trace-1",
      name: "chat_completion",
      observation_type: "llm",
      prompt_template_id: "tpl-42",
      start_time: "2026-10-14T11:08:13Z",
    };
    renderDrawer();

    const pane = mocks.spanPaneProps.mock.lastCall[0];
    expect(pane.onAction).toEqual(expect.any(Function));

    const anchor = document.createElement("button");
    document.body.appendChild(anchor);
    act(() => {
      pane.onAction("_open", anchor);
    });

    const menu = screen.getByRole("menu");
    const items = within(menu).getAllByRole("menuitem");
    expect(items).toHaveLength(1);
    expect(items[0]).toHaveTextContent("Iterate in prompt workbench");

    fireEvent.click(items[0]);
    expect(mocks.navigate).toHaveBeenCalledWith(
      "/dashboard/workbench/create/tpl-42?tab=Playground",
    );
    expect(postSpy).not.toHaveBeenCalled();
    anchor.remove();
    postSpy.mockRestore();
  });

  it("shows Share and all write actions for an editor", () => {
    mocks.canEdit = true;
    renderDrawer();

    const header = mocks.headerProps.mock.lastCall[0];
    const pane = mocks.spanPaneProps.mock.lastCall[0];
    expect(header.onShare).toEqual(expect.any(Function));
    expect(pane.onAction).toEqual(expect.any(Function));
    expect(pane.canEdit).toBe(true);
    expect(mocks.addTagsRendered).toHaveBeenCalled();

    const anchor = document.createElement("button");
    document.body.appendChild(anchor);
    act(() => {
      pane.onAction("_open", anchor);
    });

    const menu = screen.getByRole("menu");
    for (const label of [
      "Move to dataset",
      "Iterate in prompt workbench",
      "Iterate in agent playground",
      "Add Tags",
      "Annotate",
      "Add to annotation queue",
    ]) {
      expect(within(menu).getByText(label)).toBeInTheDocument();
    }
    anchor.remove();
  });
});
