import React from "react";
import PropTypes from "prop-types";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { describe, expect, it } from "vitest";
import {
  ORG_FILTERS_PARAM,
  readOrgFilterRows,
  useOrgFilterRows,
} from "../orgFilterApi";

// All projects' filters live in the URL, so a reload or a shared link opens
// the same filtered page.

const MODEL = { field: "model", operator: "in", value: ["claude-haiku-5-5"] };

function Probe({ next }) {
  const [rows, setRows] = useOrgFilterRows();
  const { search } = useLocation();
  return (
    <>
      <output data-testid="rows">{JSON.stringify(rows)}</output>
      <output data-testid="search">{search}</output>
      <button type="button" onClick={() => setRows(next)}>
        Apply
      </button>
    </>
  );
}

Probe.propTypes = { next: PropTypes.array };

const at = (url, next) =>
  render(
    <MemoryRouter initialEntries={[url]}>
      <Probe next={next} />
    </MemoryRouter>,
  );

const param = (rows) =>
  `${ORG_FILTERS_PARAM}=${encodeURIComponent(JSON.stringify(rows))}`;

describe("All projects' filters in the URL", () => {
  it("opens with the filters a link carries", () => {
    at(`/dashboard/insights/topics?${param([MODEL])}`, []);
    expect(JSON.parse(screen.getByTestId("rows").textContent)).toEqual([MODEL]);
  });

  it("keeps applied filters in the URL beside its other params", () => {
    at("/dashboard/insights/topics?state=error", [MODEL]);
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    const search = new URLSearchParams(
      screen.getByTestId("search").textContent,
    );
    expect(search.get("state")).toBe("error");
    expect(JSON.parse(search.get(ORG_FILTERS_PARAM))).toEqual([MODEL]);
    expect(JSON.parse(screen.getByTestId("rows").textContent)).toEqual([MODEL]);
  });

  it("drops the param once the filters are cleared", () => {
    at(`/dashboard/insights/topics?${param([MODEL])}`, []);
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    expect(screen.getByTestId("search").textContent).toBe("");
    expect(screen.getByTestId("rows").textContent).toBe("[]");
  });

  it("reads nothing from a value it cannot read", () => {
    expect(readOrgFilterRows(null)).toEqual([]);
    expect(readOrgFilterRows("not json")).toEqual([]);
    expect(readOrgFilterRows('{"field":"model"}')).toEqual([]);
    expect(readOrgFilterRows(JSON.stringify([MODEL, null, 3, [1]]))).toEqual([
      MODEL,
    ]);
  });
});
