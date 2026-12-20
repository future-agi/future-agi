import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import DatasetCardList from "../DatasetCardList";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../DatasetListCells", async (importOriginal) => ({
  ...(await importOriginal()),
  RowMenu: () => null,
}));

const created = new Date(Date.now() - 20_000).toISOString();
const row = {
  id: "a",
  name: "Golden",
  numberOfDatapoints: 3,
  createdAt: created,
};

afterEach(cleanup);

describe("dataset cards", () => {
  it("show the absolute created time on tap, next to the relative one", async () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <DatasetCardList
            items={[row]}
            selectedIds={[]}
            onToggle={() => {}}
            onOpen={() => {}}
            onContextMenu={() => {}}
          />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const when = screen.getByTestId("dataset-card-created");
    expect(when).toHaveTextContent("just now");
    fireEvent.touchStart(when);
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent(String(new Date(created).getFullYear()));
  });

  it("a tap on the time shows it and does not open the dataset", () => {
    const onOpen = vi.fn();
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
    fireEvent.click(screen.getByTestId("dataset-card-created"));
    expect(onOpen).not.toHaveBeenCalled();
  });

  it("puts the tap tooltip below the Created line so the title stays readable", async () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <DatasetCardList
            items={[row]}
            selectedIds={[]}
            onToggle={() => {}}
            onOpen={() => {}}
            onContextMenu={() => {}}
          />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    fireEvent.touchStart(screen.getByTestId("dataset-card-created"));
    const tip = await screen.findByRole("tooltip");
    expect(tip.getAttribute("data-popper-placement")).toMatch(/^bottom/);
  });
});
