import React, { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  app,
  beside,
  holdMoments,
  LIST,
  nearEnd,
  OTHER_WORKSPACE,
  page,
  PROJECT,
  resetApp,
  serve,
  SESSION,
  showsSession,
  showsTurns,
  traceRows,
  TRACE,
  turnsShown,
  upTo,
  WORKSPACE,
} from "./__tests__/session.fixture";
import {
  QueryClient,
  focusManager,
  keepPreviousData,
} from "@tanstack/react-query";
import { Route, Routes } from "react-router-dom";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";
import { setTopicsLiveOverride } from "src/sections/topics/topicsLiveFlag";
import { useUrlState } from "src/routes/hooks/use-url-state";
import { useScreenChoices } from "./screenChoices";
import TracesDrawer from "./TracesDrawer";
import { useStepLeft } from "./useBackStep";

const A = SESSION(1);
const B = SESSION(2);
const C = SESSION(3);
const three = (rows = {}) => ({
  sessions: {
    [A]: traceRows(3),
    [B]: traceRows(2),
    [C]: traceRows(4),
    ...rows,
  },
});
const drawer = (props = {}) => (
  <TracesDrawer
    open
    onClose={vi.fn()}
    projectId={PROJECT}
    rowData={{ session_id: A }}
    {...props}
  />
);
const button = (name) => screen.getByRole("button", { name });
const pressNext = () => fireEvent.click(button("Next"));
const pressPrev = () => fireEvent.click(button("Prev"));
// Its neighbour is known, and there is one.
const canPress = (name) =>
  waitFor(() => {
    expect(button(name)).toBeEnabled();
    expect(button(name)).not.toHaveAttribute("aria-busy");
  });

beforeEach(() => {
  resetApp();
  setTopicsLiveOverride(false);
});
afterEach(() => {
  cleanup();
  setTopicsLiveOverride(null);
});

describe("What is asked for, and when", () => {
  it("asks for the first page alone and for nothing else until its words are drawn", async () => {
    const server = serve(three());
    const letGo = server.hold(page(0));
    render(drawer({ navigationContext: LIST }));
    await waitFor(() => expect(server.asked).toHaveLength(1));
    expect(server.asked[0]).toMatchObject({
      method: "post",
      path: `/tracer/trace-session/${A}/query/`,
      body: { page_number: 0, page_size: 10, navigation: "none" },
    });
    expect(server.asked[0].body).not.toHaveProperty("navigation_context");
    // The number of comments waits as well.
    expect(app.comments.counts).toBe(false);
    expect(screen.getByTestId("session-conversation-loading")).toBeVisible();
    // Long enough for whatever else would be asked at once.
    await act(
      () =>
        new Promise((resolve) => {
          setTimeout(resolve, 60);
        }),
    );
    expect(server.asked).toHaveLength(1);

    await letGo();
    await showsTurns([1, 2, 3]);
    await waitFor(() => expect(app.comments.counts).toBe(true));
    await waitFor(() =>
      expect(server.words()).toEqual(["page 0 of 0", "beside 0"]),
    );
    const near = server.asked.find(beside);
    expect(JSON.parse(near.body.navigation_context)).toEqual(LIST);
    // Labels, and with them the project's queue, are asked for by Annotate.
    expect(
      server.asked.filter(({ path }) => path.includes("get-or-create")),
    ).toEqual([]);
  });

  it("does not read a session again when the window gets the focus back", async () => {
    const server = serve(three());
    render(drawer({ navigationContext: LIST }));
    await canPress("Next");
    const before = server.words();
    await act(async () => {
      focusManager.setFocused(false);
      focusManager.setFocused(true);
    });
    expect(server.words()).toEqual(before);
    focusManager.setFocused(undefined);
  });

  it("reads the next session ahead once one goes through the list, and shows it at once", async () => {
    const server = serve(three());
    render(drawer({ navigationContext: LIST }));
    await canPress("Next");
    // Whoever opens one session does not read a second one.
    expect(server.words()).toEqual(["page 0 of 0", "beside 0"]);
    pressNext();
    await showsTurns([1, 2]);
    await waitFor(() => expect(server.words()).toContain("page 0 of 2"));
    const letGo = server.hold(page(0, C));
    pressNext();
    // Its words are here: nothing waits.
    await showsTurns([1, 2, 3, 4]);
    expect(server.words().filter((one) => one === "page 0 of 2")).toHaveLength(
      1,
    );
    await letGo();
  });

  // The rows of a page that knows its whole list; `more` is said of its walk.
  // eslint-disable-next-line react/prop-types -- a stand-in for the page
  const Rows = ({ more = {} }) => {
    const [at, setAt] = useState(0);
    const ids = [A, B, C];
    return drawer({
      rowData: { session_id: ids[at], opened: 1 },
      navigationContext: LIST,
      walk: {
        index: at,
        total: 3,
        prevId: ids[at - 1] ?? null,
        nextId: ids[at + 1] ?? null,
        onOpen: (id) => setAt(ids.indexOf(id)),
        ...more,
      },
    });
  };
  afterEach(() => vi.restoreAllMocks());
  const soon = () =>
    act(
      () =>
        new Promise((resolve) => {
          setTimeout(resolve, 60);
        }),
    );

  it("asks for what stands around the words when the next one's are here, and for nothing of one somebody only goes by", async () => {
    const server = serve(three());
    const pass = holdMoments();
    let letGo = server.hold(page(0, B));
    render(<Rows />);
    await showsTurns([1, 2, 3]);
    await waitFor(() =>
      expect(server.words()).toEqual(["page 0 of 0", "page 0 of 1"]),
    );
    await soon();
    expect(server.answersOf()).toEqual([]);
    expect(app.comments.counts).toBe(false);
    await letGo();
    await waitFor(() => expect(server.answersOf()).toEqual([0]));
    expect(app.comments.counts).toBe(true);

    letGo = server.hold(page(0, C));
    pressNext();
    await showsTurns([1, 2]);
    await waitFor(() => expect(server.words()).toContain("page 0 of 2"));
    await soon();
    pressNext();
    await showsSession(C);
    await letGo();
    await showsTurns([1, 2, 3, 4]);
    // The last one has no next one to wait for.
    await waitFor(() => expect(server.answersOf()).toEqual([0, 2]));
    await pass();
    await soon();
    expect(server.answersOf()).toEqual([0, 2]);
    // Nobody came near the evals, and the words said that there are none.
    expect(server.evalsAsked()).toBe(0);
  });

  describe("where the server does not say how many evals there are", () => {
    // How long one has to stay after a step before they are read.
    const SETTLE_MS = 400;
    const uncounted = (n) => ({ rows: traceRows(n), total_evals: undefined });
    const begin = async () => {
      const server = serve({
        sessions: { [A]: uncounted(3), [B]: uncounted(2), [C]: uncounted(4) },
      });
      const pass = holdMoments(SETTLE_MS);
      render(<Rows />);
      await showsTurns([1, 2, 3]);
      // The one that was opened waits for nothing.
      await waitFor(() => expect(server.answersOf()).toEqual([0]));
      await waitFor(() => expect(server.evalsAsked()).toBe(1));
      return { server, pass };
    };

    it("reads no evals and answers of one that somebody goes by, though the next one's words are here", async () => {
      const { server, pass } = await begin();
      pressNext();
      await showsTurns([1, 2]);
      await waitFor(() => expect(server.words()).toContain("page 0 of 2"));
      await soon();
      expect(server.answersOf()).toEqual([0]);
      expect(server.evalsAsked()).toBe(1);

      pressNext();
      await showsTurns([1, 2, 3, 4]);
      await soon();
      expect(server.answersOf()).toEqual([0]);
      expect(server.evalsAsked()).toBe(1);
      // Of the one that somebody stays at they are read, and of no other.
      await pass();
      await waitFor(() => expect(server.answersOf()).toEqual([0, 2]));
      await waitFor(() => expect(server.evalsAsked()).toBe(2));
    });

    it("reads the evals at once while their tab is open", async () => {
      const { server } = await begin();
      fireEvent.click(screen.getByRole("tab", { name: /^Evals/ }));
      pressNext();
      await showsSession(B);
      await waitFor(() => expect(server.evalsAsked()).toBe(2));
      expect(server.answersOf()).toEqual([0]);
    });
  });

  it.each([
    ["the next one's words do not come", {}],
    ["it is not known which one is next", { nextId: null, waiting: true }],
    ["nobody knows its place in the list", { index: null, nextId: null }],
  ])(
    "asks for what stands around the words a moment after them where %s",
    async (_name, more) => {
      const server = serve(three());
      const pass = holdMoments();
      const letGo = server.hold(page(0, B));
      render(<Rows more={more} />);
      await showsTurns([1, 2, 3]);
      await soon();
      expect(server.answersOf()).toEqual([]);
      expect(app.comments.counts).toBe(false);
      await pass();
      await waitFor(() => expect(server.answersOf()).toEqual([0]));
      expect(app.comments.counts).toBe(true);
      await letGo();
    },
  );

  it("asks at once for the answers that were given while the label form is open", async () => {
    useScreenChoices.setState({ annotating: true });
    try {
      const server = serve(three());
      holdMoments();
      const letGo = server.hold(page(0, B));
      render(<Rows />);
      await showsTurns([1, 2, 3]);
      await waitFor(() => expect(server.answersOf()).toEqual([0]));
      expect(app.comments.counts).toBe(false);
      await letGo();
    } finally {
      useScreenChoices.setState({ annotating: false });
    }
  });
});

describe("Prev and Next", () => {
  it.each([PROJECT, null])(
    "go through the list of project %s it was opened from",
    async (projectId) => {
      const context = { ...LIST, project_id: projectId };
      const server = serve(three());
      render(
        drawer({ rowData: { session_id: B }, navigationContext: context }),
      );
      await canPress("Next");
      expect(button("Prev")).toBeEnabled();
      pressNext();
      await showsSession(C);
      await showsTurns([1, 2, 3, 4]);
      await waitFor(() => expect(button("Next")).toBeDisabled());
      pressPrev();
      await showsSession(B);
      server.asked
        .filter(beside)
        .forEach(({ body }) =>
          expect(JSON.parse(body.navigation_context)).toEqual(context),
        );
    },
  );

  it("take a step that was asked for before the neighbours are known", async () => {
    const server = serve(three());
    const letGo = server.hold(beside);
    render(drawer({ navigationContext: LIST }));
    await showsTurns([1, 2, 3]);
    await waitFor(() => expect(button("Next")).toHaveAttribute("aria-busy"));
    pressNext();
    await showsSession(A);
    await letGo();
    await showsSession(B);
  });

  it("stay there where the neighbours could not be read, and ask again", async () => {
    const server = serve(three());
    const letIn = server.refuse(beside);
    render(drawer({ navigationContext: LIST }));
    await showsTurns([1, 2, 3]);
    await waitFor(() =>
      expect(button("Next")).not.toHaveAttribute("aria-busy"),
    );
    expect(button("Next")).toBeEnabled();
    letIn();
    pressNext();
    await showsSession(B);
  });

  it("are not there without a list, and nobody asks for one", async () => {
    const server = serve(three());
    render(drawer({ userIdForUserMode: "old-user" }));
    await showsTurns([1, 2, 3]);
    await waitFor(() => expect(app.comments.counts).toBe(true));
    expect(screen.queryByRole("button", { name: "Next" })).toBeNull();
    expect(server.words()).toEqual(["page 0 of 0"]);
  });

  it("go through the opener's own list where it has one", async () => {
    const server = serve(three());
    const onOpen = vi.fn();
    render(
      drawer({
        rowData: { session_id: B },
        walk: {
          index: 1,
          total: 3,
          prevId: A,
          nextId: C,
          onOpen,
          which: "matches",
        },
      }),
    );
    await showsTurns([1, 2]);
    expect(screen.getByLabelText("Session 2 of 3 matches")).toHaveTextContent(
      "2 of 3 matches",
    );
    // The opener has the list: the next one is read, its neighbours are not.
    await waitFor(() =>
      expect(server.words()).toEqual(["page 0 of 1", "page 0 of 2"]),
    );
    pressNext();
    expect(onOpen).toHaveBeenLastCalledWith(C);
    pressPrev();
    expect(onOpen).toHaveBeenLastCalledWith(A);
  });

  it("ask the server for no neighbour where the opener knows them", async () => {
    const server = serve(three());
    const onOpen = vi.fn();
    render(
      drawer({
        navigationContext: LIST,
        walk: {
          index: 0,
          total: 3,
          isAtLeast: true,
          prevId: null,
          nextId: B,
          onOpen,
        },
      }),
    );
    await showsTurns([1, 2, 3]);
    expect(screen.getByLabelText("Session 1 of 3+")).toBeVisible();
    expect(button("Prev")).toBeDisabled();
    // The next one is read ahead from the first one on.
    await waitFor(() =>
      expect(server.words()).toEqual(["page 0 of 0", "page 0 of 1"]),
    );
    pressNext();
    expect(onOpen).toHaveBeenLastCalledWith(B);
    expect(server.asked.filter(beside)).toEqual([]);
  });

  it("have the opener's list read on beside the words of the row that is pressed, and after those of the next one", async () => {
    const server = serve(three());
    const lists = { [A]: vi.fn(), [B]: vi.fn() };
    const walk = { index: 0, total: 2, prevId: null, nextId: B };
    const shown = (id, opened) =>
      drawer({
        rowData: { session_id: id, opened },
        navigationContext: LIST,
        walk: { ...walk, nextId: C, readOn: lists[id], onOpen: vi.fn() },
      });
    let letGo = server.hold(page(0));
    const view = render(shown(A, 1));
    await waitFor(() => expect(server.words()).toEqual(["page 0 of 0"]));
    expect(lists[A]).toHaveBeenCalledTimes(1);
    await letGo();
    await showsTurns([1, 2, 3]);

    // Gone to with Next: the same press.
    letGo = server.hold(page(0, B));
    view.rerender(shown(B, 1));
    await waitFor(() => expect(server.words()).toContain("page 0 of 1"));
    expect(lists[B]).not.toHaveBeenCalled();
    await letGo();
    await showsTurns([1, 2]);
    await waitFor(() => expect(lists[B]).toHaveBeenCalled());

    // Another press in the list behind.
    const before = lists[A].mock.calls.length;
    view.rerender(shown(A, 2));
    expect(lists[A].mock.calls.length).toBeGreaterThan(before);
  });

  it("take the step once the opener's list is read on", async () => {
    serve(three());
    const readOn = vi.fn();
    const onOpen = vi.fn();
    const last = {
      index: 0,
      total: 1,
      prevId: null,
      nextId: null,
      waiting: true,
      readOn,
      onOpen,
    };
    const shown = (walk) => drawer({ navigationContext: LIST, walk });
    const view = render(shown(last));
    await showsTurns([1, 2, 3]);
    // Beside the words and after them: the opener reads each page once.
    await waitFor(() => expect(readOn).toHaveBeenCalledTimes(2));
    expect(button("Next")).toHaveAttribute("aria-busy");

    // A press waits for it, and says so where it can't be read.
    pressNext();
    expect(readOn).toHaveBeenCalledTimes(3);
    view.rerender(shown({ ...last, waiting: false, failed: true }));
    expect(
      await screen.findAllByText("Couldn't load the next session. Try again."),
    ).not.toHaveLength(0);
    expect(button("Next")).toBeEnabled();
    expect(onOpen).not.toHaveBeenCalled();

    pressNext();
    expect(readOn).toHaveBeenCalledTimes(4);
    view.rerender(shown({ ...last, waiting: false, nextId: B }));
    await waitFor(() => expect(onOpen.mock.calls).toEqual([[B]]));
  });

  it("tell the page behind which session is shown", async () => {
    serve(three());
    const onShow = vi.fn();
    render(drawer({ navigationContext: LIST, onShow }));
    await canPress("Next");
    expect(onShow.mock.calls).toEqual([[A]]);
    pressNext();
    await showsSession(B);
    expect(onShow.mock.calls).toEqual([[A], [B]]);
  });

  it("go through a list that holds more than sessions, and say why this one is open", async () => {
    const server = serve(three());
    const onOpen = vi.fn();
    const onClose = vi.fn();
    render(
      drawer({
        onClose,
        ariaLabel: "Helpful, 1 of 2",
        notice: (
          <div tabIndex={-1} data-testid="why">
            Asha and Ben differ
            <input aria-label="Why" />
          </div>
        ),
        walk: {
          index: 0,
          total: 2,
          prevId: null,
          nextId: "a trace",
          nextIsOther: true,
          onOpen,
        },
      }),
    );
    await showsTurns([1, 2, 3]);
    expect(
      screen.getByRole("dialog", { name: "Helpful, 1 of 2" }),
    ).toHaveTextContent("Asha and Ben differ");
    // The first of the list: nothing before it.
    expect(button("Prev")).toBeDisabled();
    // A letter in its field is a letter, and Escape leads out of the field.
    const field = screen.getByRole("textbox", { name: "Why" });
    field.focus();
    fireEvent.keyDown(field, { key: "j" });
    expect(onOpen).not.toHaveBeenCalled();
    fireEvent.keyDown(field, { key: "Escape" });
    expect(screen.getByTestId("why")).toHaveFocus();
    expect(onClose).not.toHaveBeenCalled();
    // From there the keys are the screen's.
    fireEvent.keyDown(screen.getByTestId("why"), { key: "j" });
    expect(onOpen.mock.calls).toEqual([["a trace"]]);
    // A trace is not read ahead as a session.
    expect(server.words()).toEqual(["page 0 of 0"]);
  });

  it("begin anew at the row that is pressed in the page behind, also at the same one", async () => {
    serve(three());
    const Page = () => {
      const [row, setRow] = useState({ session_id: A, opened: 1 });
      return (
        <>
          <button
            type="button"
            onClick={() =>
              setRow((was) => ({ session_id: A, opened: was.opened + 1 }))
            }
          >
            Row of the first
          </button>
          {drawer({ rowData: row, navigationContext: LIST })}
        </>
      );
    };
    render(<Page />);
    await canPress("Next");
    pressNext();
    await showsSession(B);
    // The page beside the screen is alive.
    fireEvent.click(button("Row of the first"));
    await showsSession(A);
    await showsTurns([1, 2, 3]);
  });
});

describe("A list belongs to the workspace it was read in", () => {
  const isClosed = async (server) => {
    expect(await screen.findByTestId("session-missing")).toHaveTextContent(
      "Session not found",
    );
    expect(screen.queryByRole("button", { name: "Next" })).toBeNull();
    expect(turnsShown()).toEqual([]);
    await nearEnd();
    expect(server.asked).toEqual([]);
  };

  it("asks for nothing of it in another one", async () => {
    app.workspace = OTHER_WORKSPACE;
    const server = serve(three());
    render(drawer({ navigationContext: LIST }));
    await isClosed(server);
  });

  it.each([
    ["no list where there should be one", WORKSPACE, null],
    ["no workspace", undefined, LIST],
    ["a list without a workspace", WORKSPACE, { workspace_id: undefined }],
    ["a list without a project", WORKSPACE, { project_id: undefined }],
    ["filters it can't read", WORKSPACE, { filters: null }],
    ["an order it can't read", WORKSPACE, { sort_params: null }],
  ])("shows nothing with %s", async (_name, workspace, change) => {
    app.workspace = workspace;
    const server = serve(three());
    const context =
      change === null || change === LIST ? change : { ...LIST, ...change };
    render(drawer({ navigationContext: context }));
    await isClosed(server);
  });

  it.each(["filters", "workspace"])(
    "never shows what stands in for the words while others are read: another %s",
    async (change) => {
      const server = serve({
        sessions: {
          [A]: traceRows(3, () => ({ input: "Old words" })),
          [B]: [],
        },
      });
      const queryClient = new QueryClient({
        defaultOptions: {
          queries: { placeholderData: keepPreviousData, retry: false },
        },
      });
      const view = render(drawer({ navigationContext: LIST }), { queryClient });
      await showsTurns([1, 2, 3]);
      await canPress("Next");
      // The last that is asked for with nothing else on its way.
      await waitFor(() => expect(server.answersOf()).toEqual([0]));
      const asked = server.asked.length;
      // The same list again is the same list.
      view.rerender(
        drawer({ navigationContext: JSON.parse(JSON.stringify(LIST)) }),
      );
      expect(server.asked).toHaveLength(asked);

      const letGo = server.hold(page(0));
      if (change === "workspace") app.workspace = OTHER_WORKSPACE;
      view.rerender(
        drawer({
          navigationContext:
            change === "filters" ? { ...LIST, filters: [] } : LIST,
        }),
      );
      await waitFor(() => expect(turnsShown()).toEqual([]));
      expect(screen.queryByText("Old words")).toBeNull();
      await letGo();
      if (change === "filters") await showsTurns([1, 2, 3]);
      else {
        expect(screen.getByTestId("session-missing")).toBeVisible();
        expect(server.asked).toHaveLength(asked);
      }
    },
  );
});

describe("Page by page", () => {
  const long = (n) =>
    serve({ sessions: { [A]: traceRows(n), [B]: traceRows(25) } });
  const pagesOf = (server, id = 0) =>
    server
      .words()
      .filter((one) => one.startsWith("page") && one.endsWith(`of ${id}`))
      .map((one) => Number(one.split(" ")[1]));

  it("brings in the next page as the end of the words comes near", async () => {
    const server = long(24);
    render(drawer());
    await showsTurns(upTo(10));
    expect(screen.getByText("Turns 11 to 24 are not loaded yet")).toBeVisible();
    await nearEnd();
    await showsTurns(upTo(20));
    await nearEnd();
    await showsTurns(upTo(24));
    await nearEnd();
    expect(pagesOf(server)).toEqual([0, 1, 2]);
  });

  it("asks for a page once, however often its end is near", async () => {
    const server = long(24);
    render(drawer());
    await showsTurns(upTo(10));
    const letGo = server.hold(page(1));
    await nearEnd();
    expect(
      await screen.findByTestId("session-conversation-loading-more"),
    ).toBeVisible();
    await nearEnd();
    await nearEnd();
    expect(pagesOf(server)).toEqual([0, 1]);
    await letGo();
    await showsTurns(upTo(20));
  });

  it("says that nothing could be loaded, and tries again", async () => {
    const server = long(12);
    const again = server.refuse(page(0));
    render(drawer({ navigationContext: LIST }));
    const alert = await screen.findByTestId("session-conversation-error");
    expect(alert).toHaveTextContent("Couldn't load this session");
    // Only the way on to the next one is asked for.
    await canPress("Next");
    expect(server.asked).toHaveLength(2);
    expect(server.words()).toEqual(["page 0 of 0", "beside 0"]);
    expect(app.comments.counts).toBe(false);
    again();
    fireEvent.click(within(alert).getByRole("button", { name: "Retry" }));
    await showsTurns(upTo(10));
  });

  it("keeps what is there when a later page fails, and asks for that one again", async () => {
    const server = long(24);
    const again = server.refuse(page(1));
    render(drawer());
    await showsTurns(upTo(10));
    await nearEnd();
    expect(await screen.findByText(/Couldn't load more traces/)).toBeVisible();
    expect(turnsShown()).toEqual(upTo(10));
    // It does not try by itself over and over.
    await nearEnd();
    expect(pagesOf(server)).toEqual([0, 1]);
    again();
    fireEvent.click(button("Retry"));
    await showsTurns(upTo(20));
    expect(pagesOf(server)).toEqual([0, 1, 1]);
  });

  it("says when a session has no traces", async () => {
    serve({ sessions: { [A]: [] } });
    render(drawer());
    expect(
      await screen.findByTestId("session-conversation-empty"),
    ).toHaveTextContent("No traces in this session");
  });

  it("says when the session is not here, with the way to those that are", async () => {
    serve({ sessions: { [B]: [] } });
    render(drawer());
    expect(await screen.findByTestId("session-missing")).toHaveTextContent(
      "Session not found",
    );
    expect(screen.getByRole("link", { name: "Open Sessions" })).toHaveAttribute(
      "href",
      `/dashboard/observe/${PROJECT}/sessions`,
    );
  });

  describe("all of them at once", () => {
    const loadAll = async () => {
      fireEvent.click(button("Search messages"));
      fireEvent.change(screen.getByTestId("session-search-input"), {
        target: { value: "question" },
      });
      fireEvent.click(await screen.findByTestId("session-load-all"));
    };

    it("goes on to the last page, and joins one that is on its way", async () => {
      const server = long(34);
      render(drawer());
      await showsTurns(upTo(10));
      const letGo = server.hold(page(1));
      await nearEnd();
      await loadAll();
      expect(screen.getByTestId("session-load-all")).toBeDisabled();
      await letGo();
      await waitFor(() => expect(pagesOf(server)).toEqual([0, 1, 2, 3]));
      // Everything is searched now: the line about the reach is gone.
      await waitFor(() =>
        expect(screen.queryByTestId("session-search-scope-notice")).toBeNull(),
      );
    });

    it("stops at a page that fails", async () => {
      const server = long(44);
      server.refuse(page(2));
      render(drawer());
      await showsTurns(upTo(10));
      await loadAll();
      expect(
        await screen.findByText(/Couldn't load more traces/),
      ).toBeVisible();
      expect(pagesOf(server)).toEqual([0, 1, 2]);
      expect(
        screen.getByTestId("session-search-scope-notice"),
      ).toHaveTextContent("Searched 20 of 44 turns.");
    });

    it("stops at 200 traces, also when more is asked for", async () => {
      const server = long(260);
      render(drawer());
      await showsTurns(upTo(10));
      await loadAll();
      await waitFor(() => expect(pagesOf(server)).toHaveLength(20));
      expect(
        await screen.findByText(
          /Turns 201 to 260 are not loaded\. This screen holds 200 traces at a time\./,
        ),
      ).toBeInTheDocument();
      expect(screen.queryByTestId("session-load-all")).toBeNull();
      await nearEnd();
      expect(pagesOf(server)).toHaveLength(20);
    });

    it.each(["another session", "a closed screen"])(
      "stops for %s",
      async (how) => {
        const server = long(44);
        const view = render(drawer({ navigationContext: LIST }));
        await showsTurns(upTo(10));
        await canPress("Next");
        const letGo = server.hold(page(1, A));
        await loadAll();
        if (how === "another session") {
          pressNext();
          await showsSession(B);
        } else {
          view.rerender(drawer({ navigationContext: LIST, open: false }));
          await waitFor(() =>
            expect(screen.queryByTestId("session-screen")).toBeNull(),
          );
        }
        await letGo();
        // The page that was on its way came in; no other was asked for.
        expect(pagesOf(server)).toEqual([0, 1]);
        view.rerender(drawer({ navigationContext: LIST }));
        if (how === "another session") {
          // The other session can be loaded whole by itself.
          fireEvent.click(await screen.findByTestId("session-load-all"));
          await waitFor(() => expect(pagesOf(server, 1)).toEqual([0, 1, 2]));
        }
      },
    );
  });

  it("opens at a turn further down without the pages before it, and says what is missing", async () => {
    const server = long(64);
    render(drawer({ at: { traceId: TRACE(43), turn: 43 } }));
    await waitFor(() => expect(turnsShown()).toContain(43));
    expect(pagesOf(server)).toEqual([0, 4]);
    expect(screen.getByTestId("session-hole")).toHaveTextContent(
      "Turns 11 to 40 are not loaded.",
    );
    fireEvent.click(
      within(screen.getByTestId("session-hole")).getByRole("button", {
        name: "Load",
      }),
    );
    // Its own page is not read a second time.
    await waitFor(() => expect(pagesOf(server)).toEqual([0, 4, 1, 2, 3, 5, 6]));
    expect(screen.queryByTestId("session-hole")).toBeNull();
  });
});

describe("Where it is open", () => {
  it.each([
    ["/a/:observeId", `/a/${PROJECT}`, undefined, PROJECT],
    ["/a/:observeId/:projectId", `/a/other/${PROJECT}`, undefined, PROJECT],
    ["/a/:metricId", "/a/m1", PROJECT, PROJECT],
    ["/a/:metricId", "/a/m1", undefined, undefined],
  ])(
    "knows the project by what it was given, else by the address: %s",
    async (path, address, given, expected) => {
      window.history.pushState({}, "", address);
      serve(three());
      render(
        <Routes>
          <Route path={path} element={drawer({ projectId: given })} />
        </Routes>,
      );
      await showsTurns([1, 2, 3]);
      expect(app.comments).toMatchObject({
        projectId: expected,
        targetType: "session",
        targetId: A,
      });
      expect(Boolean(screen.queryByRole("button", { name: "Annotate" }))).toBe(
        Boolean(expected),
      );
      window.history.pushState({}, "", "/");
    },
  );

  it("shows the comments of the session one went on to", async () => {
    serve(three());
    render(drawer({ navigationContext: LIST }));
    await canPress("Next");
    pressNext();
    await showsSession(B);
    expect(app.comments).toMatchObject({ projectId: PROJECT, targetId: B });
  });

  it.each([true, false])(
    "offers what changes something only to those who may: %s",
    async (canEdit) => {
      app.canEdit = canEdit;
      serve(three());
      render(drawer());
      await showsTurns([1, 2, 3]);
      ["Annotate", "Add to dataset"].forEach((name) =>
        expect(Boolean(screen.queryByRole("button", { name }))).toBe(canEdit),
      );
    },
  );

  it("adds the traces of the whole session to a dataset", async () => {
    serve({ sessions: { [A]: traceRows(24) } });
    render(drawer());
    await showsTurns(upTo(10));
    fireEvent.click(button("Add to dataset"));
    expect(await screen.findByTestId("add-dataset")).toHaveTextContent(
      "Adds the 24 traces of this session.",
    );
    expect(app.dataset.selectedTraces).toEqual(upTo(24).map(TRACE));
  });

  it("opens the trace of a turn over itself, and closes only that", async () => {
    serve(three());
    const onClose = vi.fn();
    render(drawer({ onClose }));
    await showsTurns([1, 2, 3]);
    fireEvent.click(screen.getAllByRole("button", { name: /^Open trace/ })[1]);
    expect(await screen.findByTestId("trace-detail-drawer")).toHaveAttribute(
      "data-trace-id",
      TRACE(2),
    );
    expect(app.trace.projectId).toBe(PROJECT);
    expect(app.trace.takesFocus).toBe(true);
    fireEvent.click(button("Close trace"));
    expect(screen.queryByTestId("trace-detail-drawer")).toBeNull();
    expect(turnsShown()).toEqual([1, 2, 3]);
    expect(onClose).not.toHaveBeenCalled();
  });

  describe("Back", () => {
    const place = () => `${window.location.pathname}${window.location.search}`;
    const back = () =>
      act(
        () =>
          new Promise((resolve) => {
            window.addEventListener("popstate", resolve, { once: true });
            window.history.back();
          }),
      );
    const Page = (props) => {
      const [open, setOpen] = useState(false);
      return (
        <>
          <button type="button" onClick={() => setOpen(true)}>
            Open it
          </button>
          {drawer({ open, onClose: () => setOpen(false), ...props })}
        </>
      );
    };
    const isClosed = () =>
      waitFor(() => expect(screen.queryByTestId("session-screen")).toBeNull());
    const openIt = async () => {
      fireEvent.click(button("Open it"));
      await showsTurns([1, 2, 3]);
    };
    beforeEach(() => {
      serve(three());
      window.history.pushState({}, "", "/before");
      window.history.pushState({}, "", "/list?filter=1");
    });
    afterEach(() => window.history.pushState({}, "", "/"));

    it("closes the session and nothing else, and of an open trace only the trace", async () => {
      render(<Page />);
      await openIt();
      fireEvent.click(
        screen.getAllByRole("button", { name: /^Open trace/ })[1],
      );
      await screen.findByTestId("trace-detail-drawer");
      expect(place()).toBe("/list?filter=1");
      await back();
      expect(screen.queryByTestId("trace-detail-drawer")).toBeNull();
      expect(turnsShown()).toEqual([1, 2, 3]);
      await back();
      await isClosed();
      expect(place()).toBe("/list?filter=1");
    });

    it("leaves the page once the session was closed in another way", async () => {
      render(<Page />);
      await openIt();
      fireEvent.click(button("Close (Esc)"));
      await isClosed();
      await waitFor(() =>
        expect(window.history.state?.usr?.openSession).toBeUndefined(),
      );
      await back();
      expect(place()).toBe("/before");
    });

    const stepAt = (name) => window.history.state?.usr?.[name];

    it("closes only the trace also where the list was filtered beside the session, and closing that keeps the filter", async () => {
      const Filter = () => {
        const [filter, setFilter] = useUrlState("filter", 1);
        return (
          <button type="button" onClick={() => setFilter(2)}>
            {`Filter ${filter}`}
          </button>
        );
      };
      render(
        <>
          <Filter />
          <Page />
        </>,
      );
      await openIt();
      fireEvent.click(button("Filter 1"));
      await waitFor(() => expect(place()).toBe("/list?filter=2"));
      expect(stepAt("openSession")).toBeTruthy();
      fireEvent.click(
        screen.getAllByRole("button", { name: /^Open trace/ })[1],
      );
      await screen.findByTestId("trace-detail-drawer");
      await back();
      expect(screen.queryByTestId("trace-detail-drawer")).toBeNull();
      expect(turnsShown()).toEqual([1, 2, 3]);

      fireEvent.click(button("Close (Esc)"));
      await isClosed();
      await waitFor(() => expect(stepAt("openSession")).toBeUndefined());
      expect(place()).toBe("/list?filter=2");
      expect(button("Filter 2")).toBeVisible();
      await back();
      expect(place()).toBe("/before");
    });

    it("leaves a page that was loaded again with a session and its trace open", async () => {
      const List = () => {
        useStepLeft("openSession");
        return <Page />;
      };
      const session = { openSession: "openSession-1" };
      [session, { ...session, openTrace: "openTrace-1" }].forEach((usr, k) =>
        window.history.pushState(
          { usr, key: `k${k}`, idx: k + 1 },
          "",
          "/list?filter=1",
        ),
      );
      render(<List />);
      await waitFor(() => expect(stepAt("openSession")).toBeUndefined());
      expect(place()).toBe("/list?filter=1");
      // And a session opened now has a step of its own.
      await openIt();
      expect(stepAt("openSession")).toBeTruthy();
      await back();
      await isClosed();
      await back();
      expect(place()).toBe("/before");
    });

    it("is the opener's own where its address names the session", async () => {
      render(<Page addressed />);
      await openIt();
      await back();
      expect(place()).toBe("/before");
    });
  });

  it("keeps Tab in itself where it covers the page, and only there", async () => {
    serve(three());
    const width = window.innerWidth;
    try {
      window.innerWidth = 720;
      render(
        <>
          <button type="button">In the page behind</button>
          {drawer()}
        </>,
      );
      await showsTurns([1, 2, 3]);
      const box = screen.getByTestId("session-screen");
      expect(screen.getByRole("dialog", { name: "Session" })).toHaveAttribute(
        "aria-modal",
        "true",
      );
      const stops = () =>
        [
          ...box.querySelectorAll(
            "a[href], button, input, summary, [tabindex]",
          ),
        ].filter((el) => el.tabIndex >= 0 && !el.disabled);
      act(() => stops().at(-1).focus());
      await userEvent.tab();
      expect(stops()[0]).toHaveFocus();
      await userEvent.tab({ shift: true });
      expect(stops().at(-1)).toHaveFocus();

      act(() => {
        window.innerWidth = 1440;
        window.dispatchEvent(new Event("resize"));
      });
      const dialog = screen.getByRole("dialog", { name: "Session" });
      expect(dialog).not.toHaveAttribute("aria-modal");
      act(() => stops().at(-1).focus());
      await userEvent.tab();
      expect(box).not.toContainElement(document.activeElement);
    } finally {
      window.innerWidth = width;
    }
  });

  it("covers a page of which too little would be left, from that page's edge", async () => {
    serve(three());
    const width = window.innerWidth;
    try {
      window.innerWidth = 1440;
      const page = { left: 220, words: 540 };
      const { rerender } = render(drawer());
      await showsTurns([1, 2, 3]);
      const dialog = screen.getByRole("dialog", { name: "Session" });
      expect(dialog).toHaveStyle({ width: "1037px" });
      rerender(drawer({ page }));
      expect(dialog).toHaveStyle({ width: "1220px" });
      // With room for both, it stands beside what the page says.
      act(() => {
        window.innerWidth = 2560;
        window.dispatchEvent(new Event("resize"));
      });
      expect(dialog).toHaveStyle({ width: "1400px" });
    } finally {
      window.innerWidth = width;
    }
  });

  it("asks for nothing while it is closed, and begins anew after it was", async () => {
    const server = serve(three());
    const view = render(drawer({ open: false }));
    expect(screen.queryByTestId("session-screen")).toBeNull();
    expect(server.asked).toEqual([]);
    view.rerender(drawer({ open: true }));
    await showsTurns([1, 2, 3]);
    fireEvent.click(screen.getByRole("tab", { name: "Evals" }));
    expect(screen.getByTestId("session-evals")).toBeVisible();

    fireEvent.click(button("Close (Esc)"));
    view.rerender(drawer({ open: false }));
    await waitFor(() =>
      expect(screen.queryByTestId("session-screen")).toBeNull(),
    );
    view.rerender(drawer({ open: true }));
    expect(
      await screen.findByRole("tab", { name: "Conversation" }),
    ).toHaveAttribute("aria-selected", "true");
  });
});
