/* eslint-disable react/prop-types */
import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import ConfigDiffDetail from "../ConfigDiffDetail";
import { configDiff } from "../configDiff";
import { provenanceOf } from "../provenanceModel";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => <>{children}</>,
}));
vi.mock("src/sections/common/ValueViewer/TextDiff", () => ({
  default: ({ from, to }) => (
    <div data-testid="text-diff">{`${from} -> ${to}`}</div>
  ),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

afterEach(cleanup);

describe("ConfigDiffDetail & configDiff with backend model.name configs (B6)", () => {
  it("shows model names (never temperature values) in the model row when opening a params chip", () => {
    const runA = {
      run_id: "r3",
      label: "#3",
      config: {
        model: {
          name: "gpt-4o",
          provider: "openai",
          params: { temperature: 0.2 },
        },
      },
    };
    const runB = {
      run_id: "r4",
      label: "#4",
      config: {
        model: {
          name: "gpt-4o",
          provider: "openai",
          params: { temperature: 0.9 },
        },
      },
    };

    const chips = configDiff(runA, runB);
    expect(chips.map((c) => c.label)).toEqual(["temperature 0.2 → 0.9"]);

    const { container } = render(
      <ConfigDiffDetail
        chip={chips[0]}
        a={runA}
        b={runB}
        labelA="#3"
        labelB="#4"
      />,
    );

    const cells = [...container.firstElementChild.children].map(
      (el) => el.textContent,
    );
    // Header row: ["", "#3", "#4"]
    // Model row:  ["model", "gpt-4o", "gpt-4o"]
    // Temp row:   ["temperature", "0.2", "0.9"]
    expect(cells).toEqual([
      "",
      "#3",
      "#4",
      "model",
      "gpt-4o",
      "gpt-4o",
      "temperature",
      "0.2",
      "0.9",
    ]);
  });

  it("never falls back to chip.detail parameter values when model metadata is absent", () => {
    const runA = {
      run_id: "r1",
      label: "#1",
      config: { model: { params: { temperature: 0.2 } } },
    };
    const runB = {
      run_id: "r2",
      label: "#2",
      config: { model: { params: { temperature: 0.9 } } },
    };
    const chips = configDiff(runA, runB);
    expect(chips).toHaveLength(1);
    expect(chips[0].axis).toBe("params");

    const { container } = render(
      <ConfigDiffDetail
        chip={chips[0]}
        a={runA}
        b={runB}
        labelA="#1"
        labelB="#2"
      />,
    );

    expect(screen.queryByText("model")).toBeNull();
    const cells = [...container.firstElementChild.children].map(
      (el) => el.textContent,
    );
    expect(cells).toEqual(["", "#1", "#2", "temperature", "0.2", "0.9"]);
  });

  it("diffs model names when backend configs use model.name instead of model.id", () => {
    const runA = {
      run_id: "r1",
      label: "#1",
      config: {
        model: {
          name: "gpt-4o-mini",
          provider: "openai",
          params: { temperature: 0.2 },
        },
      },
    };
    const runB = {
      run_id: "r2",
      label: "#2",
      config: {
        model: {
          name: "gpt-4o",
          provider: "openai",
          params: { temperature: 0.9 },
        },
      },
    };

    const chips = configDiff(runA, runB);
    expect(chips.map((c) => c.label)).toEqual([
      "model gpt-4o-mini → gpt-4o",
      "temperature 0.2 → 0.9",
    ]);
    expect(provenanceOf(runA).models).toEqual([
      { id: "gpt-4o-mini", role: "main", calls: null, source: "declared" },
    ]);

    const { container } = render(
      <ConfigDiffDetail
        chip={chips[0]}
        a={runA}
        b={runB}
        labelA="#1"
        labelB="#2"
      />,
    );
    const cells = [...container.firstElementChild.children].map(
      (el) => el.textContent,
    );
    expect(cells).toEqual([
      "",
      "#1",
      "#2",
      "model",
      "gpt-4o-mini",
      "gpt-4o",
      "temperature",
      "0.2",
      "0.9",
    ]);
  });
});
