import React, { useLayoutEffect } from "react";
import { act, render, screen } from "@testing-library/react";
import PropTypes from "prop-types";
import {
  BrowserRouter,
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useNavigate,
} from "react-router-dom";
import { beforeEach, describe, expect, it } from "vitest";

import { useSearchParams } from "../use-search-params";

const DEFAULTS = { tab: "first" };
let page;
let go;

// Opens /skills in the gap between a page's paint and its effects: a layout
// effect runs before the passive effects of the same commit, as a quick click does.
function LeaveAtOnce({ leave }) {
  const navigate = useNavigate();
  useLayoutEffect(() => {
    if (leave) navigate("/skills");
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  return null;
}
LeaveAtOnce.propTypes = { leave: PropTypes.bool };

function Start({ leave }) {
  const [params, setParams] = useSearchParams(DEFAULTS);
  page = { params, setParams };
  return <LeaveAtOnce leave={leave} />;
}
Start.propTypes = { leave: PropTypes.bool };

function Address() {
  go = useNavigate();
  const { pathname, search } = useLocation();
  return <output>{pathname + search}</output>;
}

// Arrives on /start from another page, as after signing in.
const show = (Router, props, leave = false) => {
  render(
    <Router {...props}>
      <Address />
      <Routes>
        <Route path="/" element={null} />
        <Route path="/start" element={<Start leave={leave} />} />
        <Route path="/skills" element={<h1>Skills</h1>} />
      </Routes>
    </Router>,
  );
  act(() => go("/start"));
};

describe.each([
  ["BrowserRouter", BrowserRouter, {}],
  ["MemoryRouter", MemoryRouter, { initialEntries: ["/"] }],
])("useSearchParams in a %s", (_name, Router, props) => {
  beforeEach(() => {
    window.history.replaceState(null, "", "/");
  });

  it("writes the default values into an address without any", () => {
    show(Router, props);
    expect(screen.getByRole("status")).toHaveTextContent("/start?tab=first");
    expect(page.params).toEqual({ tab: "first" });
  });

  it("changes a value on its own page", () => {
    show(Router, props);
    act(() => page.setParams({ tab: "second", open: "yes" }));
    expect(screen.getByRole("status")).toHaveTextContent(
      "/start?tab=second&open=yes",
    );
  });

  it("does not bring a person back who left before the default values were written", () => {
    show(Router, props, true);
    expect(screen.getByRole("heading", { name: "Skills" })).toBeVisible();
    expect(screen.getByRole("status")).toHaveTextContent(/^\/skills$/);
  });

  it("does not bring a person back when the page they left writes a value late", () => {
    show(Router, props);
    const { setParams } = page;
    act(() => go("/skills"));
    act(() => setParams({ tab: "second" }));
    expect(screen.getByRole("heading", { name: "Skills" })).toBeVisible();
    expect(screen.getByRole("status")).toHaveTextContent(/^\/skills$/);
  });
});
