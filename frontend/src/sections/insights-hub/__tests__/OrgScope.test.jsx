import React, { useState } from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { fDateTime } from "src/utils/format-time";
import OrgScope from "../OrgScope";
import {
  ORG_FIELDS_FAILED,
  ORG_FIELDS_READING,
  orgFieldsError,
  orgFieldsStale,
  orgFilterProperties,
} from "../orgFilterApi";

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

  it("says why the fields failed in the server's words, with Retry", async () => {
    // As the app's axios rejects: the server's body, flattened.
    const refused = {
      status: false,
      code: "org_filter_fields_unavailable",
      message: "Filter fields could not load. Try again.",
      statusCode: 503,
      transportCode: "ERR_BAD_RESPONSE",
    };
    state.get.mockReset().mockRejectedValue(refused);
    render(<Harness onApply={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    await screen.findByRole("dialog", { name: "Filter all projects" });
    await waitFor(
      () =>
        expect(state.panels.at(-1).catalogErrorText).toBe(
          "Filter fields could not load. Try again.",
        ),
      { timeout: 5000 },
    );
    expect(state.panels.at(-1).catalogError).toBe(true);
    expect(state.panels.at(-1).catalogLoading).toBe(false);
    const calls = state.get.mock.calls.length;
    let answer;
    state.get.mockImplementation(
      () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    );
    state.panels.at(-1).onCatalogRetry();
    await waitFor(() => expect(state.get.mock.calls.length).toBe(calls + 1));
    // The server keeps a failure for a minute: Retry asks it to read again,
    // where the panel's own reads take what it kept.
    expect(state.get.mock.calls[0][1].params).toEqual(RANGE);
    expect(state.get.mock.calls.at(-1)[1].params).toEqual({
      ...RANGE,
      retry: true,
    });
    // While Retry reads, the panel is told it is loading.
    await waitFor(() => expect(state.panels.at(-1).catalogLoading).toBe(true));
    expect(state.panels.at(-1).catalogErrorText).toBeNull();
    answer({ data: { status: true, result: { fields: FIELDS } } });
    await waitFor(() => expect(state.panels.at(-1).catalogLoading).toBe(false));
    expect(state.panels.at(-1).catalogErrorText).toBeNull();
    expect(state.panels.at(-1).properties.map((p) => p.id)).toEqual([
      "model",
      "latency",
      "tag",
    ]);
  });
});

describe("orgFieldsError", () => {
  it("is the server's sentence, else the designed one, and null until a failure", () => {
    expect(orgFieldsError({ isError: false })).toBeNull();
    // As the app's axios rejects: the server's error body, flattened.
    expect(
      orgFieldsError({
        isError: true,
        error: {
          status: false,
          code: "org_filter_fields_unavailable",
          message: "Narrow the window.",
          statusCode: 503,
          transportCode: "ERR_BAD_RESPONSE",
        },
      }),
    ).toBe("Narrow the window.");
    expect(orgFieldsError({ isError: true, error: new Error("") })).toBe(
      ORG_FIELDS_FAILED,
    );
  });

  it("is the designed sentence when no server body came, never axios's text", () => {
    const failed = (error) => orgFieldsError({ isError: true, error });
    // No response at all.
    expect(
      failed({ message: "Network Error", transportCode: "ERR_NETWORK" }),
    ).toBe(ORG_FIELDS_FAILED);
    // The request timed out.
    expect(
      failed({
        message: "timeout of 30000ms exceeded",
        transportCode: "ECONNABORTED",
      }),
    ).toBe(ORG_FIELDS_FAILED);
    // A 502 from the proxy with an empty body.
    expect(
      failed({
        message: "Request failed with status code 502",
        statusCode: 502,
        transportCode: "ERR_BAD_RESPONSE",
      }),
    ).toBe(ORG_FIELDS_FAILED);
  });
});

// The server answers the last fields it read when a read fails. They looked
// like current ones: nothing said the counts were an earlier window's.
describe("fields from an earlier read", () => {
  const as_of = "2026-12-21T19:00:00+00:00";
  const readAt = fDateTime(as_of, "MMM d, h:mm a");

  it("are listed, with a line that says so and Retry", async () => {
    state.get.mockReset().mockResolvedValue({
      data: { status: true, result: { fields: FIELDS, stale: true, as_of } },
    });
    render(<Harness onApply={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    await screen.findByRole("dialog", { name: "Filter all projects" });
    await waitFor(() => expect(state.panels.at(-1).catalogError).toBe(true));
    expect(state.panels.at(-1).catalogErrorText).toBe(
      `The latest values could not load. These were read on ${readAt}.`,
    );
    expect(state.panels.at(-1).properties.map((p) => p.id)).toEqual([
      "model",
      "latency",
      "tag",
    ]);
    // Retry reads the current ones, and the line goes.
    state.get.mockResolvedValue({
      data: { status: true, result: { fields: FIELDS } },
    });
    state.panels.at(-1).onCatalogRetry();
    await waitFor(() => expect(state.panels.at(-1).catalogError).toBe(false));
    expect(state.panels.at(-1).catalogErrorText).toBeNull();
  });

  // The read a Retry starts takes seconds, and the line and the button stayed
  // as they were meanwhile: pressed again, it only began anew.
  it.each([
    ["still an earlier read's", { stale: true, as_of }, readAt],
    ["not read at all", null, null],
  ])(
    "say they are being read again after Retry, which is gone until then: %s",
    async (_, again, from) => {
      state.get.mockReset().mockResolvedValue({
        data: { status: true, result: { fields: FIELDS, stale: true, as_of } },
      });
      render(<Harness onApply={vi.fn()} />);
      fireEvent.click(screen.getByRole("button", { name: "Filter" }));
      await screen.findByRole("dialog", { name: "Filter all projects" });
      await waitFor(() => expect(state.panels.at(-1).catalogError).toBe(true));
      const calls = state.get.mock.calls.length;
      for (const press of [1, 2]) {
        let settle;
        state.get.mockImplementation(
          () =>
            new Promise((resolve, reject) => {
              settle = again
                ? () =>
                    resolve({
                      data: {
                        status: true,
                        result: { fields: FIELDS, ...again },
                      },
                    })
                : () => reject({ response: { status: 503 } });
            }),
        );
        state.panels.at(-1).onCatalogRetry();
        await waitFor(() =>
          expect(state.panels.at(-1).catalogErrorText).toBe(ORG_FIELDS_READING),
        );
        const reading = state.panels.at(-1);
        expect(reading.catalogError).toBe(true);
        expect(reading.onCatalogRetry).toBeUndefined();
        expect(reading.properties).toHaveLength(FIELDS.length);
        expect(state.get).toHaveBeenCalledTimes(calls + press);
        settle();
        // Not read this time either: the line says so again, with Retry.
        await waitFor(() =>
          expect(state.panels.at(-1).catalogErrorText).toBe(
            from
              ? `The latest values could not load. These were read on ${from}.`
              : ORG_FIELDS_FAILED,
          ),
        );
        expect(state.panels.at(-1).onCatalogRetry).toEqual(
          expect.any(Function),
        );
      }
    },
  );

  it("read as current ones only when the server says nothing", () => {
    expect(orgFieldsStale(undefined)).toBeNull();
    expect(orgFieldsStale({ fields: FIELDS })).toBeNull();
    expect(orgFieldsStale({ fields: FIELDS, stale: false })).toBeNull();
    expect(orgFieldsStale({ fields: FIELDS, stale: true })).toBe(
      "The latest values could not load. These are from an earlier read.",
    );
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

  it("marks the count of a value read over a sample as an estimate", () => {
    const [model] = orgFilterProperties([
      {
        ...FIELDS[0],
        values: [
          { v: "gpt-5.1", count: 1200, approximate: true },
          { v: "claude-haiku", count: 83 },
        ],
      },
    ]);
    expect(model.choices).toEqual([
      { value: "gpt-5.1", label: "gpt-5.1", count: 1200, countApprox: true },
      { value: "claude-haiku", label: "claude-haiku", count: 83 },
    ]);
  });

  it("reads nothing as no fields", () => {
    expect(orgFilterProperties(undefined)).toEqual([]);
    expect(orgFilterProperties([{ column_id: "", label: "x" }])).toEqual([]);
  });
});
