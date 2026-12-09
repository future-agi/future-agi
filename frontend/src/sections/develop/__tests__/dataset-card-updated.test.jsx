import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import DatasetCardList from "../DatasetCardList";
import { isUnchangedSinceCreated } from "../DatasetListCells";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../DatasetListCells", async (importOriginal) => ({
  ...(await importOriginal()),
  RowMenu: () => null,
}));

// Aligned to a minute so +20 s stays in the same minute.
const base = Math.floor((Date.now() - 10 * 60_000) / 60_000) * 60_000;
const created = new Date(base).toISOString();
const rowOf = (updated_at) => ({
  id: "a",
  name: "Golden",
  numberOfDatapoints: 3,
  createdAt: created,
  updated_at,
});

const renderCards = (row, onOpen = () => {}) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <DatasetCardList
          items={[row]}
          selectedIds={[]}
          onToggle={() => {}}
          onOpen={onOpen}
          onContextMenu={() => {}}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );

afterEach(cleanup);

describe("dataset cards: Updated", () => {
  it("shows Updated when the dataset changed after it was created", () => {
    renderCards(rowOf(new Date(base + 2 * 60_000).toISOString()));
    const updated = screen.getByTestId("dataset-card-updated");
    expect(updated).toBeInTheDocument();
    expect(screen.getByText("Updated")).toBeInTheDocument();
    // Created keeps its own id.
    expect(screen.getByTestId("dataset-card-created")).toBeInTheDocument();
  });

  it("shows nothing extra when Updated agrees with Created to the minute", () => {
    renderCards(rowOf(new Date(base + 20_000).toISOString()));
    expect(screen.queryByTestId("dataset-card-updated")).toBeNull();
    expect(screen.queryByText("Updated")).toBeNull();
  });

  it("a tap on the Updated time does not open the dataset", () => {
    const onOpen = vi.fn();
    renderCards(rowOf(new Date(base + 2 * 60_000).toISOString()), onOpen);
    fireEvent.click(screen.getByTestId("dataset-card-updated"));
    expect(onOpen).not.toHaveBeenCalled();
  });

  it("the shared helper compares to the minute", () => {
    const t = new Date(base).toISOString();
    expect(isUnchangedSinceCreated(t, t)).toBe(true);
    expect(
      isUnchangedSinceCreated(new Date(base + 2 * 60_000).toISOString(), t),
    ).toBe(false);
    expect(isUnchangedSinceCreated(null, t)).toBe(false);
  });
});
