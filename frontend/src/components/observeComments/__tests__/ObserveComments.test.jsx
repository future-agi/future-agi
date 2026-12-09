// Observe comments: the count button, the thread side panel, @mentions in
// the composer and who may delete.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const h = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  del: vi.fn(),
}));

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: {
    get: (...args) => h.get(...args),
    post: (...args) => h.post(...args),
    delete: (...args) => h.del(...args),
  },
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-1" }),
}));
vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useOrgMembersInfinite: (orgId) => ({
    data: orgId
      ? [
          { id: "u-meera", name: "Meera Iyer", email: "meera.iyer@acme.ai" },
          { id: "u-alice", name: "Alice Park", email: "alice.park@acme.ai" },
        ]
      : [],
    isLoading: false,
  }),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

const { default: ObserveCommentsButton } = await import(
  "../ObserveCommentsButton"
);

const COMMENTS = [
  {
    id: "c1",
    target_type: "trace",
    target_id: "trace-1",
    body: "The retriever returned stale docs here",
    author: { id: "u-asha", name: "Asha Rao", email: "asha@acme.ai" },
    mentioned_users: [],
    created_at: "2026-11-01T10:00:00Z",
    can_delete: false,
  },
  {
    id: "c2",
    target_type: "trace",
    target_id: "trace-1",
    body: "@Alice Park can you look?",
    author: { id: "u-me", name: "Maya Chen", email: "maya@acme.ai" },
    mentioned_users: [
      { id: "u-alice", name: "Alice Park", email: "alice.park@acme.ai" },
    ],
    created_at: "2026-11-01T11:00:00Z",
    can_delete: true,
  },
];

const answerGets = ({ counts = { "trace-1": 2 }, comments = COMMENTS } = {}) =>
  h.get.mockImplementation((url) => {
    if (url.includes("/tracer/observe-comments/counts/")) {
      return Promise.resolve({ data: { status: true, result: { counts } } });
    }
    if (url.includes("/tracer/observe-comments/")) {
      return Promise.resolve({
        data: {
          status: true,
          result: { comments, count: comments.length },
        },
      });
    }
    return Promise.reject(new Error(`unexpected GET ${url}`));
  });

const renderButton = (props = {}) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <ObserveCommentsButton
        projectId="project-1"
        targetType="trace"
        targetId="trace-1"
        {...props}
      />
    </QueryClientProvider>,
  );

const openThread = async () => {
  fireEvent.click(await screen.findByRole("button", { name: "2 comments" }));
  return screen.findByTestId("observe-comments-drawer");
};

describe("ObserveCommentsButton", () => {
  beforeEach(() => {
    h.get.mockReset();
    h.post.mockReset();
    h.del.mockReset();
    answerGets();
    h.post.mockResolvedValue({
      data: { status: true, result: { id: "c3" } },
    });
    h.del.mockResolvedValue({
      data: { status: true, result: { id: "c2", deleted: true } },
    });
  });
  afterEach(cleanup);

  it("shows the count from the counts endpoint", async () => {
    renderButton();
    const button = await screen.findByRole("button", { name: "2 comments" });
    expect(button).toHaveTextContent("2");
    expect(h.get).toHaveBeenCalledWith("/tracer/observe-comments/counts/", {
      params: {
        project_id: "project-1",
        target_type: "trace",
        target_ids: "trace-1",
      },
    });
  });

  it("shows zero and no thread request before it is opened", async () => {
    answerGets({ counts: {} });
    renderButton();
    const button = await screen.findByRole("button", { name: "Comments" });
    expect(button).toHaveTextContent("0");
    expect(
      h.get.mock.calls.some(([url]) => url === "/tracer/observe-comments/"),
    ).toBe(false);
  });

  it("opens a side panel listing each comment's author and body", async () => {
    renderButton();
    const drawer = await openThread();

    expect(await within(drawer).findByText("Asha Rao")).toBeInTheDocument();
    expect(
      within(drawer).getByText("The retriever returned stale docs here"),
    ).toBeInTheDocument();
    expect(within(drawer).getByText("Maya Chen")).toBeInTheDocument();
    expect(within(drawer).getByTestId("observe-comment-mention")).toHaveTextContent(
      "@Alice Park",
    );
    const items = within(drawer).getAllByTestId("observe-comment");
    expect(items).toHaveLength(2);
    expect(items[0]).toHaveTextContent("Asha Rao");
    expect(h.get).toHaveBeenCalledWith("/tracer/observe-comments/", {
      params: {
        project_id: "project-1",
        target_type: "trace",
        target_id: "trace-1",
      },
    });
  });

  it("offers delete only on comments the server says can be deleted", async () => {
    renderButton();
    const drawer = await openThread();
    await within(drawer).findByText("Asha Rao");

    const items = within(drawer).getAllByTestId("observe-comment");
    expect(
      within(items[0]).queryByRole("button", { name: "Delete comment" }),
    ).not.toBeInTheDocument();
    expect(
      within(items[1]).getByRole("button", { name: "Delete comment" }),
    ).toBeInTheDocument();

    fireEvent.click(
      within(items[1]).getByRole("button", { name: "Delete comment" }),
    );
    fireEvent.click(await screen.findByRole("button", { name: "Delete" }));
    await waitFor(() =>
      expect(h.del).toHaveBeenCalledWith("/tracer/observe-comments/c2/"),
    );
  });

  it("says so when there are no comments yet", async () => {
    answerGets({ counts: { "trace-1": 0 }, comments: [] });
    renderButton();
    fireEvent.click(await screen.findByRole("button", { name: "Comments" }));
    expect(await screen.findByText("No comments yet")).toBeInTheDocument();
  });

  it("lists members after @, inserts the picked name and posts the mention", async () => {
    renderButton();
    const drawer = await openThread();
    await within(drawer).findByText("Asha Rao");

    const box = within(drawer).getByRole("textbox", { name: "Comment" });
    fireEvent.change(box, { target: { value: "Please check @Mee" } });

    const options = await screen.findAllByTestId("mention-option");
    expect(options).toHaveLength(1);
    expect(options[0]).toHaveTextContent("Meera Iyer");

    fireEvent.mouseDown(options[0]);
    expect(box).toHaveValue("Please check @Meera Iyer ");
    expect(screen.queryByTestId("mention-option")).not.toBeInTheDocument();

    fireEvent.change(box, {
      target: { value: "Please check @Meera Iyer the tool call" },
    });
    fireEvent.click(within(drawer).getByRole("button", { name: "Comment" }));

    await waitFor(() => expect(h.post).toHaveBeenCalledTimes(1));
    expect(h.post).toHaveBeenCalledWith("/tracer/observe-comments/", {
      project_id: "project-1",
      target_type: "trace",
      target_id: "trace-1",
      body: "Please check @Meera Iyer the tool call",
      mentioned_user_ids: ["u-meera"],
    });
    await waitFor(() => expect(box).toHaveValue(""));
  });

  it("drops a mention whose name was deleted from the text", async () => {
    renderButton();
    const drawer = await openThread();
    await within(drawer).findByText("Asha Rao");

    const box = within(drawer).getByRole("textbox", { name: "Comment" });
    fireEvent.change(box, { target: { value: "@Al" } });
    fireEvent.mouseDown(await screen.findByText("Alice Park"));
    expect(box).toHaveValue("@Alice Park ");

    fireEvent.change(box, { target: { value: "never mind" } });
    fireEvent.click(within(drawer).getByRole("button", { name: "Comment" }));

    await waitFor(() => expect(h.post).toHaveBeenCalledTimes(1));
    expect(h.post.mock.calls[0][1]).toMatchObject({
      body: "never mind",
      mentioned_user_ids: [],
    });
  });

  it("renders nothing without a target", () => {
    const { container } = renderButton({ targetId: undefined });
    expect(container).toBeEmptyDOMElement();
  });
  it("keeps keys pressed in the panel from reaching document shortcuts", async () => {
    const onDocKey = vi.fn();
    document.addEventListener("keydown", onDocKey);
    try {
      renderButton();
      const drawer = await openThread();
      fireEvent.keyDown(
        within(drawer).getByRole("button", { name: "Close comments" }),
        { key: "j" },
      );
      expect(onDocKey).not.toHaveBeenCalled();
    } finally {
      document.removeEventListener("keydown", onDocKey);
    }
  });
});
