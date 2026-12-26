/* eslint-disable react/prop-types */
import React from "react";
import { expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import DagDefinitionEditor from "../DagDefinitionEditor";
import { blankDag } from "../dagEditorModel";

const PAGE = 100;
const row = (id, over = {}) => ({
  id,
  name: id,
  eval_type: "llm",
  template_type: "single",
  ...over,
});
// More built-in evals than one page of the list route holds.
const catalog = {
  user: [
    row("own-eval"),
    row("own-tree", { eval_type: "dag" }),
    row("own-remote-scorer", { eval_type: "remote" }),
    row("own-composite", { template_type: "composite" }),
  ],
  system: Array.from({ length: PAGE + 56 }, (_, i) => row(`built-in-${i}`)),
};

vi.mock("src/sections/evals/hooks/useEvalsList", () => ({
  useEvalsList: ({ ownerFilter, page = 0, pageSize }) => ({
    data: {
      items: catalog[ownerFilter].slice(page * pageSize, (page + 1) * pageSize),
    },
  }),
}));
vi.mock("../DagGraph", () => ({ default: () => null }));
vi.mock("../DagTestPanel", () => ({ default: () => null }));
vi.mock("../DagNodeCard", () => ({
  default: ({ evals }) => (
    <div data-testid="offered">{evals.map((e) => e.name).join(",")}</div>
  ),
}));

it("offers an Eval node the author's own evals and every built-in one", () => {
  render(<DagDefinitionEditor dag={blankDag()} onChange={() => {}} />);
  const offered = screen.getByTestId("offered").textContent.split(",");
  expect(offered).toEqual([
    "own-eval",
    ...catalog.system.map((entry) => entry.name),
  ]);
});
