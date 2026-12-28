import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { enqueueSnackbar } from "notistack";
import {
  app,
  label,
  LIST,
  PROJECT,
  resetApp,
  scoreOf,
  serve,
  SESSION,
  showsSession,
  showsTurns,
  traceRows,
} from "./session.fixture";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { useScreenChoices } from "../screenChoices";
import TracesDrawer from "../TracesDrawer";

vi.mock("notistack", async (original) => ({
  ...(await original()),
  enqueueSnackbar: vi.fn(),
}));

const A = SESSION(1);
const B = SESSION(2);
const STARS = label(1, "Rating", "star", { no_of_stars: 5 });
const YES = label(2, "Resolved", "thumbs_up_down");
const options = (...names) => names.map((name) => ({ label: name }));
const KIND = label(3, "Kind", "categorical", {
  multi_choice: false,
  options: options("Delivery", "Return"),
});
const TOPICS = label(4, "Topics", "categorical", {
  multi_choice: true,
  options: options("Price", "Quality", "Time"),
});
const WHY = label(5, "Why", "text", { min_length: 0, max_length: 20 });
const POINTS = label(6, "Points", "numeric", { min: 0, max: 10, step_size: 1 });

const open = async (given = {}, props = {}) => {
  const server = serve({
    sessions: { [A]: traceRows(2), [B]: traceRows(3) },
    labels: [STARS, YES, KIND],
    ...given,
  });
  const view = render(
    <TracesDrawer
      open
      onClose={() => {}}
      projectId={PROJECT}
      rowData={{ session_id: A }}
      navigationContext={LIST}
      {...props}
    />,
  );
  await showsTurns([1, 2]);
  await waitFor(() => expect(app.comments.counts).toBe(true));
  return { server, ...view };
};
const annotate = () =>
  fireEvent.click(screen.getByRole("button", { name: /^Annotate/ }));
const fields = () =>
  screen.getByTestId("session-annotate-form").querySelector(".fields");
/** The form, once it knows what was answered. */
const form = async () => {
  await screen.findByTestId("session-annotate-form");
  await waitFor(() => expect(fields()).toBeEnabled());
};
const card = (name) =>
  screen.getByRole("group", { name: new RegExp(`^${name}, label`) });
const press = (name, choice) => {
  const found = ["button", "radio", "checkbox"].flatMap((role) =>
    within(card(name)).queryAllByRole(role, { name: choice }),
  );
  expect(found).toHaveLength(1);
  fireEvent.click(found[0]);
};
const kept = () => screen.getByTestId("session-annotate-kept").textContent;
const saves = (server) =>
  server.asked
    .filter(({ path }) => path.endsWith("/scores/bulk/"))
    .map(({ body }) => body);
const removals = (server) =>
  server.asked.filter(({ method }) => method === "delete");
const queues = (server) =>
  server.asked.filter(({ path }) => path.endsWith("/get-or-create-default/"));

const wide = window.innerWidth;
beforeEach(() => {
  resetApp();
  window.innerWidth = 1440;
  useScreenChoices.setState({ width: null, figure: null, annotating: false });
});
afterEach(() => {
  window.innerWidth = wide;
});

describe("Answering the labels of a session", () => {
  it("keeps an answer as it is given, alone, and says so", async () => {
    const { server } = await open();
    expect(queues(server)).toHaveLength(0);
    annotate();
    await form();
    expect(queues(server)).toHaveLength(1);
    expect(kept()).toBe("Saved as you answer");

    press("Rating", "4 of 5");
    await waitFor(() => expect(kept()).toBe("1 of 3 answered, saved"));
    press("Resolved", "Yes");
    await waitFor(() => expect(kept()).toBe("2 of 3 answered, saved"));
    expect(saves(server)).toEqual([
      {
        source_type: "trace_session",
        source_id: A,
        scores: [
          {
            label_id: STARS.id,
            value: { rating: 4 },
            notes: "",
            score_source: "human",
          },
        ],
        notes: "",
      },
      {
        source_type: "trace_session",
        source_id: A,
        scores: [
          {
            label_id: YES.id,
            value: { value: "up" },
            notes: "",
            score_source: "human",
          },
        ],
        notes: "",
      },
    ]);
  });

  it("takes an answer back when it is pressed again", async () => {
    const { server } = await open({
      scores: [scoreOf(KIND, { selected: ["Return"] })],
    });
    annotate();
    await form();
    const chosen = within(card("Kind")).getByRole("radio", { name: "Return" });
    await waitFor(() => expect(chosen).toHaveAttribute("aria-checked", "true"));
    press("Kind", "Return");
    expect(chosen).toHaveAttribute("aria-checked", "false");
    await waitFor(() => expect(removals(server)).toHaveLength(1));
    expect(saves(server)).toEqual([]);
    expect(server.scores).toEqual([]);
  });

  it("saves the last of several quick answers last", async () => {
    const { server } = await open();
    annotate();
    await form();
    const letGo = server.hold(({ path }) => path.endsWith("/scores/bulk/"));
    press("Rating", "1 of 5");
    press("Rating", "2 of 5");
    press("Rating", "5 of 5");
    expect(kept()).toBe("1 of 3 answered, saving");
    // The next one goes out once the one before has come back.
    await waitFor(() => expect(saves(server)).toHaveLength(1));
    await letGo();
    await waitFor(() => expect(kept()).toBe("1 of 3 answered, saved"));
    expect(saves(server).map(({ scores }) => scores[0].value.rating)).toEqual([
      1, 5,
    ]);
    expect(
      within(card("Rating")).getByRole("button", { name: "5 of 5" }),
    ).toHaveAttribute("aria-pressed", "true");
  });

  it("keeps an answer that could not be saved, and saves it on Retry", async () => {
    const { server } = await open();
    annotate();
    await form();
    const again = server.refuse(({ path }) => path.endsWith("/scores/bulk/"));
    press("Resolved", "No");
    expect(
      await within(card("Resolved")).findByRole("alert"),
    ).toHaveTextContent("This answer could not be saved.");
    expect(kept()).toBe("1 not saved");
    expect(
      within(card("Resolved")).getByRole("button", { name: "No" }),
    ).toHaveAttribute("aria-pressed", "true");
    again();
    press("Resolved", "Retry");
    await waitFor(() => expect(kept()).toBe("1 of 3 answered, saved"));
    expect(server.scores[0].value).toEqual({ value: "down" });
  });

  it("takes several choices where the label lets one", async () => {
    const { server } = await open({ labels: [TOPICS] });
    annotate();
    await form();
    press("Topics", "Price");
    press("Topics", "Time");
    await waitFor(() =>
      expect(server.scores[0]?.value).toEqual({ selected: ["Price", "Time"] }),
    );
    press("Topics", "Price");
    await waitFor(() =>
      expect(server.scores[0].value).toEqual({ selected: ["Time"] }),
    );
  });

  it("keeps a text or a number once one leaves its field, when it fits", async () => {
    const { server } = await open({ labels: [WHY, POINTS] });
    annotate();
    await form();
    const text = within(card("Why")).getByRole("textbox", { name: "Why" });
    fireEvent.change(text, { target: { value: "Too slow" } });
    expect(saves(server)).toEqual([]);
    fireEvent.blur(text);
    await waitFor(() => expect(server.scores).toHaveLength(1));
    expect(server.scores[0].value).toEqual({ text: "Too slow" });

    const number = within(card("Points")).getByRole("spinbutton");
    fireEvent.change(number, { target: { value: "12" } });
    fireEvent.blur(number);
    expect(within(card("Points")).getByRole("alert")).toBeVisible();
    expect(server.scores).toHaveLength(1);
    fireEvent.change(number, { target: { value: "7" } });
    fireEvent.blur(number);
    await waitFor(() => expect(server.scores).toHaveLength(2));
    expect(server.scores[1].value).toEqual({ value: 7 });
    // Emptied it is taken back.
    fireEvent.change(text, { target: { value: "" } });
    fireEvent.blur(text);
    await waitFor(() => expect(server.scores).toHaveLength(1));
  });

  it("sends a note with its answer, and lets it wait for one", async () => {
    const { server } = await open();
    annotate();
    await form();
    press("Rating", "Add note");
    const note = screen.getByRole("textbox", { name: "Note for Rating" });
    fireEvent.change(note, { target: { value: "Polite" } });
    fireEvent.blur(note);
    expect(saves(server)).toEqual([]);
    press("Rating", "3 of 5");
    await waitFor(() => expect(server.scores).toHaveLength(1));
    expect(server.scores[0]).toMatchObject({
      value: { rating: 3 },
      notes: "Polite",
    });
  });

  it("goes with the keys: a digit answers, and the next label is on", async () => {
    const { server } = await open();
    annotate();
    await form();
    expect(card("Rating")).toHaveFocus();
    fireEvent.keyDown(card("Rating"), { key: "4" });
    expect(card("Resolved")).toHaveFocus();
    fireEvent.keyDown(card("Resolved"), { key: "2" });
    expect(card("Kind")).toHaveFocus();
    fireEvent.keyDown(card("Kind"), { key: "ArrowUp" });
    expect(card("Resolved")).toHaveFocus();
    await waitFor(() => expect(server.scores).toHaveLength(2));
    expect(server.scores.map(({ value }) => value)).toEqual([
      { rating: 4 },
      { value: "down" },
    ]);
    fireEvent.keyDown(card("Resolved"), { key: "Escape" });
    await waitFor(() =>
      expect(screen.queryByTestId("session-annotate-form")).toBeNull(),
    );
    // Only the form was closed.
    expect(screen.getByTestId("session-screen")).toBeVisible();
  });
});

describe("The answers that are stored", () => {
  const isStored = ({ path }) => path.endsWith("/scores/for-source/");
  const friendly = () => scoreOf(STARS, { rating: 4 }, { notes: "Friendly" });
  const star = (n) =>
    within(card("Rating")).getByRole("button", { name: `${n} of 5` });
  /** The form as it opens while they are kept back. */
  const opens = async (given, keep) => {
    useScreenChoices.setState({ annotating: true });
    const server = serve({
      sessions: { [A]: traceRows(2) },
      labels: [STARS, YES],
      ...given,
    });
    const release = keep(server);
    render(
      <TracesDrawer
        open
        onClose={() => {}}
        projectId={PROJECT}
        rowData={{ session_id: A }}
        navigationContext={LIST}
      />,
    );
    await screen.findByTestId("session-annotate-form");
    return { server, release };
  };

  it("are waited for: until they are here nothing is answered, and nothing lost", async () => {
    const { server, release } = await opens({ scores: [friendly()] }, (one) =>
      one.hold(isStored),
    );
    expect(kept()).toBe("Loading your answers");
    expect(card("Rating")).toHaveFocus();
    fireEvent.keyDown(card("Rating"), { key: "4" });
    expect(card("Rating")).toHaveFocus();
    fireEvent.click(star(2));
    expect(star(2)).toHaveAttribute("aria-pressed", "false");
    expect(star(2)).toBeDisabled();
    await release();
    await waitFor(() => expect(fields()).toBeEnabled());
    expect(star(4)).toHaveAttribute("aria-pressed", "true");
    expect(saves(server)).toEqual([]);
    expect(removals(server)).toEqual([]);

    // What was written about the one before goes along with the new one.
    fireEvent.keyDown(card("Rating"), { key: "2" });
    await waitFor(() =>
      expect(server.scores).toEqual([
        expect.objectContaining({ value: { rating: 2 }, notes: "Friendly" }),
      ]),
    );
  });

  it("are read again on Retry where they could not be loaded", async () => {
    const { server, release } = await opens({ scores: [friendly()] }, (one) =>
      one.refuse(isStored, 400),
    );
    await waitFor(() =>
      expect(kept()).toBe("Your answers could not be loaded. Retry"),
    );
    expect(fields()).toBeDisabled();
    release();
    const retry = screen.getByRole("button", { name: "Retry" });
    retry.focus();
    fireEvent.click(retry);
    await waitFor(() => expect(fields()).toBeEnabled());
    expect(star(4)).toHaveAttribute("aria-pressed", "true");
    // The button is gone, and the keys are still the form's.
    expect(card("Rating")).toHaveFocus();
    fireEvent.keyDown(document.activeElement, { key: "2" });
    await waitFor(() => expect(server.scores[0].value).toEqual({ rating: 2 }));
  });

  it("are read, and can be changed, where the words could not be loaded", async () => {
    const { server } = await opens({ scores: [friendly()] }, (one) => {
      one.refuse(({ path }) => path.endsWith("/query/"), 400);
    });
    await waitFor(() => expect(fields()).toBeEnabled());
    expect(star(4)).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(star(2));
    await waitFor(() => expect(kept()).toBe("1 of 2 answered, saved"));
    expect(server.scores[0].value).toEqual({ rating: 2 });
  });

  /** An answer given while what is kept back is on its way, and the drawer
   * closed before that. */
  const leaves = async (keep, scores = [friendly()]) => {
    const drawer = (isOpen) => (
      <TracesDrawer
        open={isOpen}
        onClose={() => {}}
        projectId={PROJECT}
        rowData={{ session_id: A }}
        navigationContext={LIST}
      />
    );
    useScreenChoices.setState({ annotating: true });
    const server = serve({
      sessions: { [A]: traceRows(2) },
      labels: [STARS],
      scores,
    });
    const { rerender } = render(drawer(true));
    await form();
    const release = keep(server);
    press("Rating", "2 of 5");
    await waitFor(() => expect(saves(server)).toHaveLength(1));
    rerender(drawer(false));
    await waitFor(() =>
      expect(screen.queryByTestId("session-screen")).toBeNull(),
    );
    return { server, release, comesBack: () => rerender(drawer(true)) };
  };
  const isSaving = ({ path }) => path.endsWith("/scores/bulk/");

  it("are waited for where the screen is opened again while one is still being saved", async () => {
    const { release, comesBack } = await leaves((one) => one.hold(isSaving));
    comesBack();
    await screen.findByTestId("session-annotate-form");
    expect(kept()).toBe("Loading your answers");
    expect(fields()).toBeDisabled();
    await release();
    await form();
    expect(star(2)).toHaveAttribute("aria-pressed", "true");
    expect(kept()).toBe("1 of 1 answered, saved");
  });

  it("are said to be without one that could not be saved after the screen was closed", async () => {
    const told = vi.mocked(enqueueSnackbar).mockClear();
    const { server, release } = await leaves((one) => {
      const letGo = one.hold(isSaving);
      return () => {
        one.refuse(isSaving);
        return letGo();
      };
    }, []);
    expect(told).not.toHaveBeenCalled();
    await release();
    await waitFor(() =>
      expect(told).toHaveBeenCalledWith("Your answer could not be saved.", {
        variant: "error",
      }),
    );
    expect(server.scores).toEqual([]);
  });

  it.each([
    ["the read after it was saved is", isStored],
    ["it is", ({ path }) => path.endsWith("/scores/bulk/")],
  ])(
    "are the new ones where the screen is closed while %s on its way",
    async (_name, onItsWay) => {
      const drawer = (isOpen) => (
        <TracesDrawer
          open={isOpen}
          onClose={() => {}}
          projectId={PROJECT}
          rowData={{ session_id: A }}
          navigationContext={LIST}
        />
      );
      useScreenChoices.setState({ annotating: true });
      const server = serve({
        sessions: { [A]: traceRows(2) },
        labels: [STARS],
        scores: [friendly()],
      });
      const { rerender } = render(drawer(true));
      await form();
      const release = server.hold(onItsWay);
      const before = server.asked.filter(onItsWay).length;
      press("Rating", "2 of 5");
      await waitFor(() =>
        expect(server.asked.filter(onItsWay)).toHaveLength(before + 1),
      );
      rerender(drawer(false));
      await waitFor(() =>
        expect(screen.queryByTestId("session-screen")).toBeNull(),
      );
      await release();
      await waitFor(() => expect(server.answersOf()).toEqual([0, 0]));
      expect(server.scores[0].value).toEqual({ rating: 2 });

      // What stands there at once, before anything is read again.
      server.hold(isStored);
      rerender(drawer(true));
      await form();
      expect(star(2)).toHaveAttribute("aria-pressed", "true");
      expect(star(4)).toHaveAttribute("aria-pressed", "false");
    },
  );

  it("never replace what somebody is typing", async () => {
    const { server } = await open({
      labels: [WHY, STARS, YES],
      scores: [scoreOf(WHY, { text: "Slow" }), friendly()],
    });
    annotate();
    await form();
    const text = within(card("Why")).getByRole("textbox", { name: "Why" });
    const note = screen.getByRole("textbox", { name: "Note for Rating" });
    fireEvent.change(text, { target: { value: "Too slow" } });
    fireEvent.change(note, { target: { value: "Polite" } });
    // Answered in another tab, and read here with the next answer.
    server.scores = [
      scoreOf(WHY, { text: "Fast" }),
      scoreOf(STARS, { rating: 5 }, { notes: "Rude" }),
    ];
    press("Resolved", "Yes");
    await waitFor(() =>
      expect(star(5)).toHaveAttribute("aria-pressed", "true"),
    );
    expect(text).toHaveValue("Too slow");
    expect(note).toHaveValue("Polite");
    fireEvent.blur(text);
    fireEvent.blur(note);
    await waitFor(() =>
      expect(server.scores).toEqual(
        expect.arrayContaining([
          expect.objectContaining({ value: { text: "Too slow" } }),
          expect.objectContaining({ value: { rating: 5 }, notes: "Polite" }),
        ]),
      ),
    );
  });
});

describe("The form", () => {
  it("goes on to the next session, and begins at its first label", async () => {
    const { server } = await open();
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Next" })).not.toHaveAttribute(
        "aria-busy",
      ),
    );
    annotate();
    await form();
    press("Rating", "4 of 5");
    fireEvent.click(screen.getByRole("button", { name: "Next session" }));
    await showsSession(B);
    await showsTurns([1, 2, 3]);
    await waitFor(() => expect(card("Rating")).toHaveFocus());
    // The project's labels are known: they are not asked for again.
    expect(queues(server)).toHaveLength(1);
    // The last of the list has no next one.
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Next session" })).toBeNull(),
    );
    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    expect(screen.queryByTestId("session-annotate-form")).toBeNull();
  });

  it("is open again the next time only from the list of sessions", async () => {
    const first = await open();
    annotate();
    await form();
    first.unmount();
    const second = await open();
    await form();
    second.unmount();
    // A session opened from elsewhere is there to be read.
    await open({}, { navigationContext: undefined });
    expect(screen.queryByTestId("session-annotate-form")).toBeNull();
  });

  it("says what a label is where the project has none, and is not remembered", async () => {
    const { server } = await open({ labels: [] });
    annotate();
    const box = await screen.findByRole("dialog", { name: "Annotations" });
    expect(box).toHaveTextContent("This project has no labels yet.");
    fireEvent.click(within(box).getByRole("button", { name: "Add label" }));
    expect(screen.getByTestId("add-label-drawer")).toBeInTheDocument();
    server.labels = [STARS];
    app.labelsChanged();
    await form();
    expect(card("Rating")).toBeVisible();
  });
});

describe("The answers that were given", () => {
  it("stand beside the words with who gave them", async () => {
    await open({
      scores: [
        scoreOf(STARS, { rating: 4 }, { notes: "Friendly" }),
        scoreOf(
          YES,
          { value: "down" },
          { annotator_name: "Maria", annotator_email: "maria@example.com" },
        ),
      ],
    });
    const given = await screen.findByTestId("session-annotations");
    expect(given).toHaveTextContent(/Annotations by you and Maria/);
    expect(given).toHaveTextContent(/Rating4 of 5.*Friendly/);
    expect(given).toHaveTextContent(/ResolvedNo/);
    // The button says how many are one's own.
    expect(screen.getByRole("button", { name: /^Annotate/ })).toHaveTextContent(
      "1",
    );
  });

  it("are read by those who may not answer, for whom no queue is made", async () => {
    app.canEdit = false;
    const { server } = await open({
      scores: [scoreOf(STARS, { rating: 4 }, { notes: "Friendly" })],
    });
    const given = await screen.findByTestId("session-annotations");
    expect(given).toHaveTextContent(/Rating4 of 5.*Friendly/);
    expect(screen.queryByRole("button", { name: /^Annotate/ })).toBeNull();
    fireEvent.keyDown(document.activeElement, { key: "a" });
    expect(screen.queryByTestId("session-annotate-form")).toBeNull();
    expect(queues(server)).toHaveLength(0);
    expect(saves(server)).toHaveLength(0);
  });

  it("stay when the project has given their label up", async () => {
    await open({ scores: [scoreOf(STARS, { rating: 4 })], labels: [YES] });
    annotate();
    await form();
    expect(screen.queryByRole("group", { name: /^Rating, label/ })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Close annotations" }));
    expect(screen.getByTestId("session-annotations")).toHaveTextContent(
      /by you.*Rating4 of 5/,
    );
  });

  it("are one press away in one column, where the facts are in the bar", async () => {
    const wide = window.innerWidth;
    window.innerWidth = 800;
    try {
      const { unmount } = await open({
        scores: [scoreOf(STARS, { rating: 4 })],
      });
      const line = await screen.findByText(/1 answer$/);
      expect(line).toBeVisible();
      fireEvent.click(line.closest("summary"));
      expect(screen.getByTestId("session-annotations")).toHaveTextContent(
        /by you.*Rating4 of 5/,
      );
      unmount();
      // Without an answer the line would say the facts a second time.
      await open();
      expect(document.querySelector("details.slim")).not.toBeVisible();
    } finally {
      window.innerWidth = wide;
    }
  });

  it("follow what one answers", async () => {
    await open();
    expect(screen.queryByTestId("session-annotations")).toBeNull();
    annotate();
    await form();
    press("Kind", "Delivery");
    fireEvent.click(screen.getByRole("button", { name: "Close annotations" }));
    expect(screen.getByTestId("session-annotations")).toHaveTextContent(
      /by you.*KindDelivery/,
    );
  });
});
