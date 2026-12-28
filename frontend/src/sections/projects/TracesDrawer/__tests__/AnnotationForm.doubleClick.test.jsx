import React from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  label,
  LIST,
  PROJECT,
  resetApp,
  serve,
  SESSION,
  showsSession,
  showsTurns,
  traceRows,
} from "./session.fixture";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { useScreenChoices } from "../screenChoices";
import { AnnotationForm } from "../SessionAnnotations";
import TracesDrawer from "../TracesDrawer";

const wide = window.innerWidth;
beforeEach(() => {
  resetApp();
  window.innerWidth = 1440;
  useScreenChoices.setState({ width: null, figure: null, annotating: false });
});
afterEach(() => {
  vi.restoreAllMocks();
  window.innerWidth = wide;
});

const button = (name) => screen.getByRole("button", { name });
/** Waits until it is known which session comes next. */
const knowsNext = () =>
  waitFor(() => expect(button("Next")).not.toHaveAttribute("aria-busy"));

// Next session or Done stands where Annotate did.
it.each([
  ["Next session", true],
  ["Done", false],
])("a double click on Annotate does not press %s", (name, hasNext) => {
  const now = vi.spyOn(Date, "now").mockReturnValue(1200);
  const onNext = vi.fn();
  const onClose = vi.fn();
  render(
    <AnnotationForm
      sessionId="session-1"
      labels={[]}
      answers={{ state: "ready", answerOf: () => null }}
      hasNext={hasNext}
      openedAt={{ current: 1000 }}
      onNext={onNext}
      onClose={onClose}
      onAddLabel={() => {}}
    />,
  );
  const [on, other] = hasNext ? [onNext, onClose] : [onClose, onNext];
  fireEvent.click(button(name), { detail: 2 });
  expect(on).not.toHaveBeenCalled();
  fireEvent.click(button(name), { detail: 1 });
  expect(on).toHaveBeenCalledTimes(1);
  now.mockReturnValue(5000);
  fireEvent.click(button(name), { detail: 2 });
  expect(on).toHaveBeenCalledTimes(2);
  expect(other).not.toHaveBeenCalled();
});

const [A, B, C] = [1, 2, 3].map(SESSION);
/** The first of three sessions, on the screen. */
const open = async (
  labels = [label(1, "Rating", "star", { no_of_stars: 5 })],
) => {
  const server = serve({
    sessions: { [A]: traceRows(2), [B]: traceRows(3), [C]: traceRows(4) },
    labels,
  });
  render(
    <TracesDrawer
      open
      onClose={() => {}}
      projectId={PROJECT}
      rowData={{ session_id: A }}
      navigationContext={LIST}
    />,
  );
  await showsTurns([1, 2]);
  await knowsNext();
  return server;
};

const asksLabels = ({ path }) => path.endsWith("/get-or-create-default/");
/** Presses Annotate once; the project's labels are on their way until they
 * are let go. */
const annotateFirst = async () => {
  const server = await open();
  const letGo = server.hold(asksLabels);
  const start = Date.now();
  const now = vi.spyOn(Date, "now").mockReturnValue(start);
  fireEvent.click(button(/^Annotate/), { detail: 1 });
  await waitFor(() => expect(server.asked.some(asksLabels)).toBe(true));
  expect(useScreenChoices.getState().annotating).toBe(true);
  return { letGo, after: (ms) => now.mockReturnValue(start + ms) };
};

it("opens the form when the labels come after a double click on Annotate", async () => {
  const { letGo, after } = await annotateFirst();
  after(200);
  fireEvent.click(button(/^Annotate/), { detail: 2 });
  expect(useScreenChoices.getState().annotating).toBe(true);
  await letGo();
  expect(
    await screen.findByTestId("session-annotate-form"),
  ).toBeInTheDocument();
});

it("opens the form after a double click on Annotate in the menu of one column", async () => {
  window.innerWidth = 800;
  await open();
  fireEvent.click(button("More"));
  const line = screen.getByRole("menuitem", { name: "Annotate" });
  fireEvent.click(line, { detail: 1 });
  expect(useScreenChoices.getState().annotating).toBe(true);
  // The menu is closing, and its line is still there.
  expect(line).toBeInTheDocument();
  fireEvent.click(line, { detail: 2 });
  expect(useScreenChoices.getState().annotating).toBe(true);
  expect(
    await screen.findByTestId("session-annotate-form"),
  ).toBeInTheDocument();
});

it("takes Annotate back with a press of its own while the labels are on their way", async () => {
  const { letGo, after } = await annotateFirst();
  after(5000);
  fireEvent.click(button(/^Annotate/), { detail: 1 });
  expect(useScreenChoices.getState().annotating).toBe(false);
  await letGo();
  expect(screen.queryByTestId("session-annotate-form")).toBeNull();
});

it("keeps the box of a project without labels open after a double click on Annotate", async () => {
  await open([]);
  const start = Date.now();
  const now = vi.spyOn(Date, "now").mockReturnValue(start);
  fireEvent.click(button(/^Annotate/), { detail: 1 });
  const box = await screen.findByRole("dialog", { name: "Annotations" });
  // It lies over the button now.
  const layer = box.closest(".MuiPopover-root");
  const behind = layer.querySelector(".MuiBackdrop-root");
  now.mockReturnValue(start + 200);
  fireEvent.click(behind, { detail: 2 });
  expect(useScreenChoices.getState().annotating).toBe(true);
  now.mockReturnValue(start + 5000);
  fireEvent.click(behind, { detail: 1 });
  expect(useScreenChoices.getState().annotating).toBe(false);
  await waitFor(() => expect(box).not.toBeInTheDocument());
});

it("goes on by two sessions with two quick presses", async () => {
  await open();
  const start = Date.now();
  const now = vi.spyOn(Date, "now").mockReturnValue(start);
  fireEvent.click(button(/^Annotate/));
  await screen.findByRole("button", { name: "Next session" });
  // The press that opened the form counts, on the screen as well.
  now.mockReturnValue(start + 200);
  fireEvent.click(button("Next session"), { detail: 2 });
  await showsSession(A);

  now.mockReturnValue(start + 5000);
  fireEvent.click(button("Next session"), { detail: 1 });
  await showsSession(B);
  await showsTurns([1, 2, 3]);
  await knowsNext();
  now.mockReturnValue(start + 5300);
  fireEvent.click(button("Next session"), { detail: 2 });
  await showsSession(C);
});
