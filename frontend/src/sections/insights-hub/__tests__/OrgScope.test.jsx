import React, { useState } from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import OrgScope from "../OrgScope";
import { orgFilterProperties } from "../orgFilterApi";

// All projects' Filter: a panel titled "Filter all projects" with only the
// System fields the projects share, their values merged with counts, and a
// count over every project.

const state = vi.hoisted(() => ({ get: vi.fn(), panels: [] }));
vi.mock("src/utils/axios", () => ({ default: { get: state.get } }));
// The shared panel, reduced to what it was given.
/* eslint-disable react/prop-types */
vi.mock("src/sections/projects/LLMTracing/TraceFilterPanel", () => ({
  default: function Panel(props) {
    state.panels.push(props);
    if (!props.open) return null;
    return (
      <div role="dialog" aria-label={props.title}>
        <ul>
          {props.properties.map((property) => (
            <li key={property.id}>{property.name}</li>
          ))}
        </ul>
        <button
          type="button"
          onClick={() =>
            props.onApply([
              { field: "model", operator: "in", value: ["gpt-5.1"] },
            ])
          }
        >
          Apply Model
        </button>
      </div>
    );
  },
}));
/* eslint-enable react/prop-types */

const RANGE = {
  start: "2026-12-11T12:00:00.000Z",
  end: "2026-12-18T12:00:00.000Z",
};
const FIELDS = [
  {
    column_id: "model",
    label: "Model",
    type: "string",
    projects: 3,
    values: [
      { v: "gpt-5.1", count: 1204 },
      { v: "claude-haiku", count: 80 },
    ],
  },
  { column_id: "latency", label: "Latency", type: "number", projects: 3 },
  { column_id: "tag", label: "Tag", type: "string", projects: 2, values: [] },
];

function Harness({ onApply, matchCount }) {
  const [rows, setRows] = useState([]);
  const [anchor, setAnchor] = useState(null);
  return (
    <OrgScope
      range={RANGE}
      rows={rows}
      onApply={(next) => {
        setRows(next);
        onApply(next);
      }}
      matchCount={matchCount}
      anchor={anchor}
      onAnchor={setAnchor}
    />
  );
}
Harness.propTypes = { onApply: PropTypes.func, matchCount: PropTypes.object };

beforeEach(() => {
  state.panels = [];
  state.get.mockReset().mockResolvedValue({
    data: { status: true, result: { fields: FIELDS } },
  });
});

describe("the All projects Filter", () => {
  it("opens Filter all projects with the projects' shared System fields", async () => {
    render(<Harness onApply={vi.fn()} />);
    expect(screen.getByText("Past 7D")).toBeVisible();
    await waitFor(() =>
      expect(state.get).toHaveBeenCalledWith(
        expect.stringContaining("/tracer/topics/org-filter-fields/"),
        expect.objectContaining({ params: RANGE }),
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    const panel = await screen.findByRole("dialog", {
      name: "Filter all projects",
    });
    await waitFor(() => expect(panel).toHaveTextContent("Model"));
    expect(panel).toHaveTextContent("Latency");
    const shown = state.panels.at(-1);
    expect(shown.aiGrounding).toBe("schema");
    expect(shown.properties.every((p) => p.category === "system")).toBe(true);
  });

  it("applies what the panel sets and marks the pill", async () => {
    const onApply = vi.fn();
    render(<Harness onApply={onApply} />);
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    fireEvent.click(await screen.findByRole("button", { name: "Apply Model" }));
    expect(onApply).toHaveBeenCalledWith([
      { field: "model", operator: "in", value: ["gpt-5.1"] },
    ]);
    expect(
      screen.getByRole("button", { name: "Filter · 1 applied" }),
    ).toBeVisible();
  });

  it("hands the panel the count over every project", async () => {
    const count = { matched: 1257, total: 184230, many: "sessions" };
    render(<Harness onApply={vi.fn()} matchCount={count} />);
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    await screen.findByRole("dialog", { name: "Filter all projects" });
    expect(state.panels.at(-1).matchCount).toEqual(count);
  });

  // A read that ran out of time is not asked again at once: on a loaded
  // server the same read would only add to the load.
  it("does not ask again for fields that ran out of time", async () => {
    state.get.mockReset().mockRejectedValue({ response: { status: 503 } });
    render(<Harness onApply={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    await screen.findByRole("dialog", { name: "Filter all projects" });
    await waitFor(() => expect(state.panels.at(-1).catalogError).toBe(true));
    expect(state.get).toHaveBeenCalledTimes(1);
  });
});

describe("orgFilterProperties", () => {
  it("offers listed values as choices, each with its count across projects", () => {
    const [model, latency, tag] = orgFilterProperties(FIELDS);
    expect(model).toEqual({
      id: "model",
      name: "Model",
      category: "system",
      type: "string",
      choices: [
        { value: "gpt-5.1", label: "gpt-5.1", count: 1204 },
        { value: "claude-haiku", label: "claude-haiku", count: 80 },
      ],
    });
    // A number and a field with no listed values take a typed value.
    expect(latency).toEqual({
      id: "latency",
      name: "Latency",
      category: "system",
      type: "number",
    });
    expect(tag.choices).toBeUndefined();
  });

  it("reads nothing as no fields", () => {
    expect(orgFilterProperties(undefined)).toEqual([]);
    expect(orgFilterProperties([{ column_id: "", label: "x" }])).toEqual([]);
  });
});
