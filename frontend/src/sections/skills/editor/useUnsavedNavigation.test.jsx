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
});
