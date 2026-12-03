import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { BrowserRouter, useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { afterEach, describe, expect, it } from "vitest";
import PropTypes from "prop-types";

import useUnsavedNavigation from "./useUnsavedNavigation";

function Harness({ dirty, ownedParams }) {
  const guard = useUnsavedNavigation(dirty, { ownedParams });
  const location = useLocation();
  const navigate = useNavigate();
  const [, setParams] = useSearchParams();
  const setParam = (key, value) => setParams((previous) => {
    const next = new URLSearchParams(previous);
    if (value) next.set(key, value);
    else next.delete(key);
    return next;
  });
  return <>
    <div>{location.pathname}</div>
    <div>{`search=${location.search}`}</div>
    <button onClick={() => navigate("/next")}>Go next</button>
    <button onClick={() => navigate("/next?assist=draft")}>Go next with assist</button>
    <button onClick={() => setParam("assist", "draft")}>Open assist</button>
    <button onClick={() => setParam("assist", null)}>Close assist</button>
    <button onClick={() => setParam("other", "1")}>Set other</button>
    <button onClick={() => setParams((previous) => {
      const next = new URLSearchParams(previous);
      next.set("assist", "description");
      next.set("run", "failed-run");
      next.set("case", "case-id");
      return next;
    })}>Open assist from run</button>
    {guard.blocked && <div role="dialog"><button onClick={guard.cancel}>Stay</button><button onClick={guard.proceed}>Leave</button></div>}
  </>;
}
Harness.propTypes = { dirty: PropTypes.bool, ownedParams: PropTypes.arrayOf(PropTypes.string) };
afterEach(cleanup);

describe("editor navigation guard", () => {
  it("blocks router navigation, lets the user stay, and removes interception on unmount", () => {
    window.history.replaceState({ idx: 0 }, "", "/editor");
    const { unmount } = render(<BrowserRouter><Harness dirty /></BrowserRouter>);
    fireEvent.click(screen.getByRole("button", { name: "Go next" }));
    expect(window.location.pathname).toBe("/editor");
    fireEvent.click(screen.getByRole("button", { name: "Stay" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    unmount();
    render(<BrowserRouter><Harness dirty={false} /></BrowserRouter>);
    fireEvent.click(screen.getByRole("button", { name: "Go next" }));
    expect(window.location.pathname).toBe("/next");
  });

  it("restores native Back before confirmation and resumes it only after Leave", async () => {
    window.history.replaceState({ idx: 0 }, "", "/previous");
    window.history.pushState({ idx: 1 }, "", "/editor");
    render(<BrowserRouter><Harness dirty /></BrowserRouter>);
    await act(async () => window.history.back());
    await screen.findByRole("dialog");
    expect(window.location.pathname).toBe("/editor");
    expect(screen.getByText("/editor")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Leave" }));
    await waitFor(() => expect(window.location.pathname).toBe("/previous"));
    expect(screen.getByText("/previous")).toBeInTheDocument();
  });

  it("lets owned search params change on the same page, but still asks for other params and other pages", () => {
    window.history.replaceState({ idx: 0 }, "", "/editor");
    render(<BrowserRouter><Harness dirty ownedParams={["assist"]} /></BrowserRouter>);
    fireEvent.click(screen.getByRole("button", { name: "Open assist" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(window.location.search).toBe("?assist=draft");
    expect(screen.getByText("search=?assist=draft")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Close assist" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(window.location.search).toBe("");
    fireEvent.click(screen.getByRole("button", { name: "Set other" }));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(window.location.search).toBe("");
    fireEvent.click(screen.getByRole("button", { name: "Stay" }));
    fireEvent.click(screen.getByRole("button", { name: "Go next with assist" }));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(window.location.pathname).toBe("/editor");
    fireEvent.click(screen.getByRole("button", { name: "Stay" }));
    fireEvent.click(screen.getByRole("button", { name: "Go next" }));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(window.location.pathname).toBe("/editor");
    fireEvent.click(screen.getByRole("button", { name: "Leave" }));
    expect(window.location.pathname).toBe("/next");
  });

  it("asks before a search-param-only change when the hook owns no params", () => {
    window.history.replaceState({ idx: 0 }, "", "/editor");
    render(<BrowserRouter><Harness dirty /></BrowserRouter>);
    fireEvent.click(screen.getByRole("button", { name: "Open assist" }));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(window.location.search).toBe("");
  });

  it("lets native Back across an owned search param through without asking", async () => {
    window.history.replaceState({ idx: 0 }, "", "/editor");
    window.history.pushState({ idx: 1 }, "", "/editor?assist=draft");
    render(<BrowserRouter><Harness dirty ownedParams={["assist"]} /></BrowserRouter>);
    expect(screen.getByText("search=?assist=draft")).toBeInTheDocument();
    await act(async () => window.history.back());
    await screen.findByText("search=");
    expect(window.location.pathname).toBe("/editor");
    expect(window.location.search).toBe("");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("still asks before native Back to another page when the hook owns params", async () => {
    window.history.replaceState({ idx: 0 }, "", "/previous");
    window.history.pushState({ idx: 1 }, "", "/editor?assist=draft");
    render(<BrowserRouter><Harness dirty ownedParams={["assist"]} /></BrowserRouter>);
    await act(async () => window.history.back());
    await screen.findByRole("dialog");
    expect(window.location.pathname).toBe("/editor");
    expect(window.location.search).toBe("?assist=draft");
    expect(screen.getByText("search=?assist=draft")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Leave" }));
    await waitFor(() => expect(window.location.pathname).toBe("/previous"));
    expect(screen.getByText("/previous")).toBeInTheDocument();
  });

  it("still asks before native Back that changes a param the hook does not own", async () => {
    window.history.replaceState({ idx: 0 }, "", "/editor?other=1");
    window.history.pushState({ idx: 1 }, "", "/editor");
    render(<BrowserRouter><Harness dirty ownedParams={["assist"]} /></BrowserRouter>);
    await act(async () => window.history.back());
    await screen.findByRole("dialog");
    expect(window.location.pathname).toBe("/editor");
    expect(window.location.search).toBe("");
    expect(screen.getByText("search=")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Stay" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(window.location.search).toBe("");
  });

  it("drops an open leave prompt when native Back stays on the same view, and asks afresh for the next leave", async () => {
    window.history.replaceState({ idx: 0 }, "", "/previous");
    window.history.pushState({ idx: 1 }, "", "/editor");
    window.history.pushState({ idx: 2 }, "", "/editor?assist=draft");
    render(<BrowserRouter><Harness dirty ownedParams={["assist"]} /></BrowserRouter>);
    // Jump two entries back to another page: blocked and restored.
    await act(async () => window.history.go(-2));
    await screen.findByRole("dialog");
    expect(window.location.search).toBe("?assist=draft");
    // One Back to the same view passes through and leaves no stale relative step behind.
    await act(async () => window.history.back());
    await screen.findByText("search=");
    expect(window.location.pathname).toBe("/editor");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    // The next leave still asks, and Leave resumes the step from the current entry.
    await act(async () => window.history.back());
    await screen.findByRole("dialog");
    expect(window.location.pathname).toBe("/editor");
    expect(window.location.search).toBe("");
    fireEvent.click(screen.getByRole("button", { name: "Leave" }));
    await waitFor(() => expect(window.location.pathname).toBe("/previous"));
    expect(screen.getByText("/previous")).toBeInTheDocument();
  });

  it("drops an open leave prompt on a same-view Back even after the edits were saved", async () => {
    window.history.replaceState({ idx: 0 }, "", "/previous");
    window.history.pushState({ idx: 1 }, "", "/editor");
    window.history.pushState({ idx: 2 }, "", "/editor?assist=draft");
    const { rerender } = render(<BrowserRouter><Harness dirty ownedParams={["assist"]} /></BrowserRouter>);
    await act(async () => window.history.go(-2));
    await screen.findByRole("dialog");
    // Autosave finishes while the prompt is open.
    rerender(<BrowserRouter><Harness dirty={false} ownedParams={["assist"]} /></BrowserRouter>);
    await act(async () => window.history.back());
    await screen.findByText("search=");
    expect(window.location.pathname).toBe("/editor");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    // With nothing unsaved, the next Back leaves directly.
    await act(async () => window.history.back());
    await waitFor(() => expect(window.location.pathname).toBe("/previous"));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("drops an open leave prompt when a saved draft moves to another entry of the editor, and asks again later", async () => {
    window.history.replaceState({ idx: 0 }, "", "/editor");
    window.history.pushState({ idx: 1 }, "", "/previous");
    window.history.pushState({ idx: 2 }, "", "/editor?other=1");
    window.history.go(-2);
    await waitFor(() => expect(window.location.search).toBe(""));
    expect(window.location.pathname).toBe("/editor");
    const { rerender } = render(<BrowserRouter><Harness dirty ownedParams={["assist"]} /></BrowserRouter>);
    // Forward to another page: blocked and restored.
    await act(async () => window.history.forward());
    await screen.findByRole("dialog");
    expect(window.location.pathname).toBe("/editor");
    // Autosave finishes, then a two-entry jump lands on the same editor with a param it does not own.
    rerender(<BrowserRouter><Harness dirty={false} ownedParams={["assist"]} /></BrowserRouter>);
    await act(async () => window.history.go(2));
    await screen.findByText("search=?other=1");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    // New edits still ask before leaving.
    rerender(<BrowserRouter><Harness dirty ownedParams={["assist"]} /></BrowserRouter>);
    fireEvent.click(screen.getByRole("button", { name: "Go next" }));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(window.location.pathname).toBe("/editor");
    fireEvent.click(screen.getByRole("button", { name: "Stay" }));
  });

  it("drops an open leave prompt when an owned param is set on the same view", async () => {
    window.history.replaceState({ idx: 0 }, "", "/previous");
    window.history.pushState({ idx: 1 }, "", "/editor");
    render(<BrowserRouter><Harness dirty ownedParams={["assist"]} /></BrowserRouter>);
    await act(async () => window.history.back());
    await screen.findByRole("dialog");
    fireEvent.click(screen.getByRole("button", { name: "Open assist" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(window.location.search).toBe("?assist=draft");
    fireEvent.click(screen.getByRole("button", { name: "Go next" }));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(window.location.pathname).toBe("/editor");
    fireEvent.click(screen.getByRole("button", { name: "Stay" }));
  });

  it("does not ask for run or case changes when the hook owns them", () => {
    window.history.replaceState({ idx: 0 }, "", "/editor?run=old&case=old");
    render(<BrowserRouter><Harness dirty ownedParams={["assist", "run", "case"]} /></BrowserRouter>);
    fireEvent.click(screen.getByRole("button", { name: "Open assist from run" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(window.location.search).toBe("?run=failed-run&case=case-id&assist=description");
    fireEvent.click(screen.getByRole("button", { name: "Set other" }));
    expect(screen.getByRole("dialog")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Stay" }));
  });
});
