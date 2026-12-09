import React from "react";
import { expect, it } from "vitest";
import { fireEvent, screen, within } from "@testing-library/react";
import { renderMcp } from "../testing/renderMcp";
import ToolCallCards from "./ToolCallCards";

// Deliberately out of order, the way a mixed server response can arrive.
const rows = [
  { id: "c1", tool: "nov_22", started_at: "2025-11-22T10:00:00Z" },
  { id: "c2", tool: "oct_20", started_at: "2025-10-20T10:00:00Z" },
  { id: "c3", tool: "nov_24", started_at: "2025-11-24T10:00:00Z" },
  { id: "c4", tool: "nov_21", started_at: "2025-11-21T10:00:00Z" },
  { id: "c5", tool: "nov_23", started_at: "2025-11-23T10:00:00Z" },
];

const cardOrder = () =>
  within(screen.getByRole("list", { name: "Tool calls" }))
    .getAllByText(/^(oct|nov)_\d+$/)
    .map((node) => node.textContent);

const NEWEST = ["nov_24", "nov_23", "nov_22", "nov_21", "oct_20"];

const pickSort = (label) => {
  fireEvent.mouseDown(screen.getByRole("combobox", { name: "Sort by" }));
  fireEvent.click(screen.getByRole("option", { name: label }));
};

it("lists tool-call cards newest first by default, whatever order they arrive in", () => {
  renderMcp(
    <ToolCallCards rows={rows} formatTime={(v) => v} onOpen={() => {}} />,
  );
  expect(cardOrder()).toEqual(NEWEST);
});

it("returns to newest first after picking oldest first", () => {
  renderMcp(
    <ToolCallCards rows={rows} formatTime={(v) => v} onOpen={() => {}} />,
  );
  pickSort("Oldest first");
  expect(cardOrder()).toEqual([...NEWEST].reverse());
  pickSort("Newest first");
  expect(cardOrder()).toEqual(NEWEST);
});
