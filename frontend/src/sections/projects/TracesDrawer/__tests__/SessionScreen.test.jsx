import React, { useState } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { focusManager } from "@tanstack/react-query";
import {
  app,
  LIST,
  PROJECT,
  resetApp,
  serve,
  SESSION,
  showsSession,
  showsTurns,
  TRACE,
  traceRow,
  traceRows,
  upTo,
} from "./session.fixture";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { useScreenChoices } from "../screenChoices";
import TracesDrawer from "../TracesDrawer";
import { useTraceDrawerStore } from "../useTraceDrawerStore";

const copied = vi.hoisted(() => vi.fn());
vi.mock("src/utils/utils", async (original) => ({
  ...(await original()),
  copyToClipboard: copied,
}));

const A = SESSION(1);
const B = SESSION(2);
const two = () => serve({ sessions: { [A]: traceRows(3), [B]: traceRows(2) } });
const show = (props = {}) =>
  render(
    <TracesDrawer
      open
      onClose={vi.fn()}
      projectId={PROJECT}
      rowData={{ session_id: A }}
      {...props}
    />,
  );
const button = (name) => screen.getByRole("button", { name });
const key = (name, more = {}) =>
  fireEvent.keyDown(document.activeElement ?? document.body, {
    key: name,
    ...more,
  });
const inMenu = (name, role = "menuitem") => {
  fireEvent.click(button("More"));
  return screen.getByRole(role, { name });
};
const root = () => screen.getByTestId("session-screen");
const selected = () =>
  Number(
    screen
      .getAllByTestId("session-trace")
      .find((el) => el.dataset.selected === "true").dataset.traceIndex,
  ) + 1;

const wide = window.innerWidth;
beforeEach(() => {
  resetApp();
  copied.mockClear();
  window.innerWidth = 1440;
  useScreenChoices.setState({ width: null, figure: null, annotating: false });
  useTraceDrawerStore.setState({ viewType: "markdown" });
});
afterEach(() => {
  window.innerWidth = wide;
  vi.restoreAllMocks();
});

describe("The bar", () => {
  const facts = {
    duration: 105,
    total_cost: 0.000029999999999999997,
    total_tokens: 4321,
    user_id: "user-42",
  };

  it("says what is known of the session in one line, and each of it exactly in Details", async () => {
    serve({ sessions: { [A]: { rows: traceRows(3), ...facts } } });
    show();
    await showsTurns([1, 2, 3]);
    const line = button(/^Details of this session: /);
    expect(line).toHaveTextContent(/1 min 45 s.*3 turns.*\$0\.0001.*user-42/);
    fireEvent.click(line);
    const box = screen.getByRole("dialog", { name: "Details of this session" });
    [
      /Duration1 min 45 s \(105 s\)/,
      /Traces3/,
      // Every digit, and none that adding up brought in.
      /Cost\$0\.00003(?!\d)/,
      /Tokens4,321/,
      /Useruser-42/,
      new RegExp(`Session ID${A}`),
    ].forEach((text) => expect(box).toHaveTextContent(text));
    // A value is named by itself, and pressed it is copied.
    fireEvent.click(within(box).getByRole("button", { name: A }));
    expect(copied).toHaveBeenCalledWith(A);
  });

  it("gives the ID the customer's app sent, as the list does, and the internal one beside it", async () => {
    serve({
      sessions: {
        [A]: traceRows(2),
        [B]: { rows: traceRows(2), session_name: "wc-0002" },
      },
    });
    show({
      navigationContext: LIST,
      // What the row of the list knows stands there at once.
      facts: {
        startedAt: null,
        durationMs: null,
        traces: null,
        cost: null,
        tokens: null,
        userId: null,
        name: "wc-0001",
      },
    });
    await showsTurns([1, 2]);
    const says = async (name, id) => {
      const line = await screen.findByRole("button", {
        name: /^Details of this session/,
      });
      fireEvent.click(line);
      const about = { name: "Details of this session" };
      const box = screen.getByRole("dialog", about);
      expect(box).toHaveTextContent(`Session ID${name}Internal ID${id}`);
      fireEvent.keyDown(box, { key: "Escape" });
      await waitFor(() =>
        expect(screen.queryByRole("dialog", about)).toBeNull(),
      );
      fireEvent.click(inMenu("Copy session ID"));
      expect(copied).toHaveBeenLastCalledWith(name);
    };
    await says("wc-0001", A);
    const next = await screen.findByRole("button", { name: "Next" });
    await waitFor(() => expect(next).toBeEnabled());
    fireEvent.click(next);
    await showsSession(B);
    await showsTurns([1, 2]);
    await says("wc-0002", B);
  });

  it("says nothing of what was not recorded", async () => {
    serve({
      sessions: { [A]: { rows: traceRows(3), duration: 0, total_cost: 0 } },
    });
    show();
    await showsTurns([1, 2, 3]);
    expect(screen.getByTestId("session-facts")).not.toHaveTextContent(
      /\$|N\/A/,
    );
    fireEvent.click(button(/^Details of this session/));
    const box = screen.getByRole("dialog", { name: "Details of this session" });
    expect(box).not.toHaveTextContent(/Cost|Duration|Tokens|User/);
  });

  it("calls the cost observed where only some calls were seen, and says which", async () => {
    serve({
      sessions: {
        [A]: {
          rows: traceRows(3),
          total_cost: 0.25,
          coverage: {
            scope: "observed_requests",
            source_summary_present: true,
            request_count: 3,
            coverage_unknown: true,
          },
        },
      },
    });
    show();
    await showsTurns([1, 2, 3]);
    expect(screen.getByTestId("session-facts")).toHaveTextContent(
      "$0.25 observed",
    );
    fireEvent.click(button(/^Details of this session/));
    const box = screen.getByRole("dialog", { name: "Details of this session" });
    expect(box).toHaveTextContent(/Observed cost\$0\.25/);
    expect(
      within(box).getByRole("note", { name: "Capture coverage" }),
    ).toHaveTextContent("Usage counts only the 3 model calls we received");
  });

  it.each([
    [0, "$0.00 observed", "$0.00"],
    [null, "", "Unknown"],
  ])(
    "keeps an observed cost of 0 apart from one nobody knows: %s",
    async (cost, line, exact) => {
      serve({
        sessions: {
          [A]: {
            rows: traceRows(3),
            total_cost: cost,
            coverage: {
              scope: "observed_requests",
              source_summary_present: true,
              request_count: 0,
              coverage_unknown: true,
            },
          },
        },
      });
      show();
      await showsTurns([1, 2, 3]);
      const facts = screen.getByTestId("session-facts");
      if (line) expect(facts).toHaveTextContent(line);
      else expect(facts).not.toHaveTextContent(/\$|observed/);
      fireEvent.click(button(/^Details of this session/));
      const box = screen.getByRole("dialog", {
        name: "Details of this session",
      });
      expect(box).toHaveTextContent(`Observed cost${exact}`);
      expect(
        within(box).getByRole("note", { name: "Capture coverage" }),
      ).toHaveTextContent("We haven't received any model calls");
    },
  );

  it("shows what the opener's row knows before anything has come", async () => {
    const server = two();
    const letGo = server.hold(() => true);
    show({
      facts: {
        startedAt: "2026-12-01T10:00:00Z",
        durationMs: 105_000,
        traces: 3,
        cost: null,
        tokens: null,
        userId: "user-42",
        observed: false,
      },
    });
    expect(screen.getByTestId("session-facts")).toHaveTextContent(
      /1 min 45 s.*3 turns.*user-42/,
    );
    await letGo();
  });

  it("shares the session, and has the comments of it", async () => {
    two();
    show();
    await showsTurns([1, 2, 3]);
    expect(button("Comments")).toBeVisible();
    expect(app.comments).toMatchObject({
      projectId: PROJECT,
      targetType: "session",
      targetId: A,
    });
    fireEvent.click(inMenu("Share..."));
    expect(screen.getByTestId("share-dialog")).toHaveTextContent(
      `session:${A}`,
    );
    expect(screen.getByTestId("share-dialog")).toHaveAttribute(
      "data-project-id",
      PROJECT,
    );
  });

  it("copies the link of the session, and of the turn one is on", async () => {
    two();
    show();
    await showsTurns([1, 2, 3]);
    const address = `${window.location.origin}/dashboard/observe/${PROJECT}/session/${A}`;
    fireEvent.click(button("Copy link"));
    expect(copied).toHaveBeenLastCalledWith(address);
    fireEvent.click(screen.getAllByTestId("session-timeline-bar")[1]);
    fireEvent.click(button("Copy link"));
    expect(copied).toHaveBeenLastCalledWith(`${address}?trace=${TRACE(2)}`);
    fireEvent.click(button("Copy link to turn 3"));
    expect(copied).toHaveBeenLastCalledWith(`${address}?trace=${TRACE(3)}`);
  });

  it("copies the ID and the whole conversation as text", async () => {
    two();
    show();
    await showsTurns([1, 2, 3]);
    fireEvent.click(inMenu("Copy session ID"));
    expect(copied).toHaveBeenLastCalledWith(A);
    fireEvent.click(inMenu("Copy conversation"));
    expect(copied).toHaveBeenLastCalledWith(
      upTo(3)
        .map((n) => `User: Question ${n}\n\nAgent: Reply ${n}`)
        .join("\n\n"),
    );
    expect(inMenu("Open in new tab")).toHaveAttribute(
      "href",
      `/dashboard/observe/${PROJECT}/session/${A}`,
    );
  });
});

describe("The keys", () => {
  // eslint-disable-next-line react/prop-types -- a page for these tests
  const Page = ({ onPageKey, ...props }) => {
    const [open, setOpen] = useState(true);
    React.useEffect(() => {
      document.addEventListener("keydown", onPageKey);
      return () => document.removeEventListener("keydown", onPageKey);
    });
    return (
      <>
        <button type="button">In the page</button>
        <TracesDrawer
          open={open}
          onClose={() => setOpen(false)}
          projectId={PROJECT}
          rowData={{ session_id: A }}
          navigationContext={LIST}
          {...props}
        />
      </>
    );
  };
  const begin = async (props) => {
    const heard = vi.fn();
    const server = two();
    render(<Page onPageKey={(event) => heard(event.key)} {...props} />);
    await showsTurns([1, 2, 3]);
    await waitFor(() =>
      expect(button("Next")).not.toHaveAttribute("aria-busy"),
    );
    return { heard, server };
  };

  it("are the screen's as soon as it opens: the words hold the focus", async () => {
    await begin();
    expect(screen.getByTestId("session-conversation-stream")).toHaveFocus();
  });

  it("J and K go to the next and the previous session, with Shift to the next turn", async () => {
    await begin();
    key("J", { shiftKey: true });
    expect(selected()).toBe(2);
    key("K", { shiftKey: true });
    expect(selected()).toBe(1);
    key("j");
    await showsSession(B);
    await showsTurns([1, 2]);
    expect(screen.getByTestId("session-conversation-stream")).toHaveFocus();
    await waitFor(() =>
      expect(button("Prev")).not.toHaveAttribute("aria-busy"),
    );
    key("k");
    await showsSession(A);
  });

  it("O opens the trace of the turn one is on, and is then not the screen's", async () => {
    await begin();
    key("J", { shiftKey: true });
    key("o");
    expect(await screen.findByTestId("trace-detail-drawer")).toHaveAttribute(
      "data-trace-id",
      TRACE(2),
    );
  });

  it("/ searches, ? shows them all", async () => {
    await begin();
    key("/");
    expect(screen.getByTestId("session-search-input")).toHaveFocus();
    // While one types they are letters.
    key("j");
    expect(root().dataset.sessionId).toBe(A);
    key("Escape");
    key("?");
    expect(
      screen.getByRole("dialog", { name: "Keyboard shortcuts" }),
    ).toHaveTextContent(/Next, previous session.*J.*K/);
  });

  it("Escape closes what is open, one after the other, and then the screen", async () => {
    await begin();
    key("/");
    key("Escape");
    expect(screen.queryByTestId("session-search-input")).toBeNull();
    key("Escape");
    await waitFor(() =>
      expect(screen.queryByTestId("session-screen")).toBeNull(),
    );
  });

  it("never reach the page behind while the focus is in the screen", async () => {
    const { heard } = await begin();
    // T means nothing here; there it opens another tab.
    ["a", "j", "t", "1"].forEach((name) => key(name));
    expect(heard).not.toHaveBeenCalled();
    // What goes with Ctrl or Cmd is the app's.
    key("k", { metaKey: true });
    expect(heard).toHaveBeenLastCalledWith("k");
  });

  it("are the page's own while the focus is in the page", async () => {
    const { heard } = await begin();
    button("In the page").focus();
    key("j");
    key("Escape");
    expect(heard.mock.calls.flat()).toEqual(["j", "Escape"]);
    expect(root().dataset.sessionId).toBe(A);
  });

  it("are the screen's before the page's with the focus nowhere", async () => {
    const { heard } = await begin();
    document.activeElement.blur();
    expect(document.body).toHaveFocus();
    key("a");
    expect(heard).not.toHaveBeenCalled();
    key("t");
    expect(heard).toHaveBeenLastCalledWith("t");
  });
});

describe("The width", () => {
  const grip = () => screen.getByRole("separator");
  const px = () => screen.getByRole("dialog", { name: "Session" }).style.width;
  const widthOf = () =>
    getComputedStyle(screen.getByRole("dialog", { name: "Session" })).width;

  it("leaves some of the page, and is kept as somebody pulled it", async () => {
    two();
    const view = show();
    await showsTurns([1, 2, 3]);
    expect(widthOf()).toBe("1037px");
    fireEvent.keyDown(grip(), { key: "ArrowLeft" });
    expect(widthOf()).toBe("1077px");
    view.unmount();
    show();
    await showsTurns([1, 2, 3]);
    expect(widthOf()).toBe("1077px");
    fireEvent.doubleClick(grip());
    expect(widthOf()).toBe("1037px");
    expect(px()).toBe("");
  });

  it("is the whole window where little would be left of the page", async () => {
    window.innerWidth = 1024;
    two();
    show();
    await showsTurns([1, 2, 3]);
    expect(widthOf()).toBe("1024px");
    expect(screen.queryByRole("separator")).toBeNull();
    expect(
      within(
        (fireEvent.click(button("More")), screen.getByRole("menu")),
      ).queryByText("Full width"),
    ).toBeNull();
  });
});

describe("The evals of a session", () => {
  const one = (n, over = {}) => ({
    id: `e${n}`,
    eval_name: `Eval ${n}`,
    output_type: "Pass/Fail",
    result: "Passed",
    score: null,
    status: "completed",
    created_at: "2026-12-01T10:00:00Z",
    ...over,
  });

  const tab = () => screen.getByRole("tab", { name: /^Evals/ });
  const total = () => screen.getByTestId("session-evals-count");
  const soon = () =>
    act(
      () =>
        new Promise((resolve) => {
          setTimeout(resolve, 60);
        }),
    );

  it("are counted by the words, and read once somebody comes near their tab", async () => {
    const server = serve({
      sessions: {
        [A]: [
          traceRow(0, { evals_metrics: { a: { name: "Tone", score: 40 } } }),
          traceRow(1),
        ],
      },
      evals: [one(1), one(2)],
    });
    show();
    await showsTurns([1, 2]);
    // Two of the whole session and one of a turn.
    expect(total()).toHaveTextContent("3");
    await waitFor(() => expect(app.comments.counts).toBe(true));
    await soon();
    expect(server.evalsAsked()).toBe(0);

    fireEvent.pointerEnter(tab());
    await waitFor(() => expect(server.evalsAsked()).toBe(1));
    await soon();
    fireEvent.click(tab());
    const panel = screen.getByTestId("session-evals");
    expect(within(panel).getByText("Eval 1")).toBeVisible();
    expect(panel).toHaveTextContent(/Tone.*40%/);
    expect(server.evalsAsked()).toBe(1);
    expect(total()).toHaveTextContent("3");
    // Through the tabs with the arrows as well.
    fireEvent.keyDown(screen.getByRole("tab", { name: /^Evals/ }), {
      key: "ArrowLeft",
    });
    expect(screen.getByRole("tab", { name: "Conversation" })).toHaveFocus();
    await showsTurns([1, 2]);
  });

  /** Goes to another window, and comes back. */
  const comesBack = () =>
    act(async () => {
      focusManager.setFocused(false);
      focusManager.setFocused(true);
    });
  afterEach(() => focusManager.setFocused(undefined));

  it("are read for their number where the server does not say it", async () => {
    const server = serve({
      sessions: { [A]: { rows: traceRows(2), total_evals: undefined } },
      evals: [one(1), one(2)],
    });
    show();
    await showsTurns([1, 2]);
    await waitFor(() => expect(total()).toHaveTextContent("2"));
    expect(server.evalsAsked()).toBe(1);
  });

  it("are not counted a second time by themselves where the server could not", async () => {
    const server = serve({
      sessions: { [A]: { rows: traceRows(2), total_evals: null } },
      evals: [one(1), one(2)],
    });
    show();
    await showsTurns([1, 2]);
    await waitFor(() => expect(app.comments.counts).toBe(true));
    await soon();
    expect(server.evalsAsked()).toBe(0);
    expect(screen.queryByTestId("session-evals-count")).toBeNull();
    fireEvent.pointerEnter(tab());
    await waitFor(() => expect(total()).toHaveTextContent("2"));
  });

  it("follow what is new once somebody comes back to the window, as the answers do", async () => {
    const server = serve({
      sessions: { [A]: traceRows(2) },
      evals: [one(1)],
    });
    show();
    await showsTurns([1, 2]);
    await waitFor(() => expect(server.answersOf()).toEqual([0]));
    await soon();
    expect(total()).toHaveTextContent("1");
    expect(server.evalsAsked()).toBe(0);
    server.evals.push(one(2));
    // The answers are read again when they are older than a minute.
    const now = Date.now();
    vi.spyOn(Date, "now").mockImplementation(() => now + 61_000);
    await comesBack();
    await waitFor(() => expect(total()).toHaveTextContent("2"));
    await waitFor(() => expect(server.answersOf()).toEqual([0, 0]));
    // And the time after that.
    server.evals.push(one(3));
    Date.now.mockImplementation(() => now + 122_000);
    await comesBack();
    await waitFor(() => expect(total()).toHaveTextContent("3"));
  });
});

describe("A session opened at one of its turns", () => {
  it("stands at that turn, with the others in one line each", async () => {
    // The place of the words is found by measuring them.
    vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockReturnValue(600);
    const long = `Begins. ${"More words follow. ".repeat(40)}Ends.`;
    serve({ sessions: { [A]: traceRows(6, () => ({ output: long })) } });
    show({ at: { traceId: TRACE(4) } });
    await waitFor(() => expect(selected()).toBe(4));
    const isOpen = (el) =>
      el.querySelector(".reply").classList.contains("open");
    screen
      .getAllByTestId("session-trace")
      .forEach((el) => expect(isOpen(el)).toBe(el.dataset.traceIndex === "3"));
  });

  it("begins at its beginning when that turn is not in it", async () => {
    serve({ sessions: { [A]: traceRows(3) } });
    show({ at: { traceId: "nowhere" } });
    await showsTurns([1, 2, 3]);
    await act(async () => {});
    expect(selected()).toBe(1);
  });
});
