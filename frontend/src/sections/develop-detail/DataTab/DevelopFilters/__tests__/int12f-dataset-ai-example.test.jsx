import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  afterAll,
  afterEach,
  beforeAll,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import { useDevelopFilterStore } from "../../../states";

const fixture = vi.hoisted(() => ({ columns: [] }));

vi.mock("src/api/develop/develop-detail", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetColumnConfig: () => fixture.columns,
  useGetJsonColumnSchema: () => ({ data: undefined }),
}));
vi.mock("src/routes/hooks", () => ({
  useParams: () => ({ dataset: "dataset-example" }),
}));
vi.mock("../../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ gridApi: { current: null } }),
}));
vi.mock("src/api/develop/row-collab", () => ({
  useAssignments: () => ({ data: undefined }),
  useTranslateInfo: () => ({ data: undefined }),
}));
vi.mock("src/hooks/use-ai-filter", () => ({
  useAIFilter: () => ({ parseQuery: vi.fn(), loading: false, error: null }),
}));

let DevelopFilterBox;

beforeAll(async () => {
  // Tests and prototype builds normally omit the live AI input.
  vi.stubEnv("MODE", "development");
  vi.stubEnv("VITE_PROTOTYPE_MODE", "false");
  ({ default: DevelopFilterBox } = await import("../DevelopFilterBox"));
}, 120_000);

afterEach(() => {
  cleanup();
  useDevelopFilterStore.getState().resetFilters();
  vi.restoreAllMocks();
});

afterAll(() => vi.unstubAllEnvs());

const column = (name, extra) => ({
  field: name,
  headerName: name,
  col: { id: name, name, data_type: "text", ...extra },
});

async function openFilter(width) {
  useDevelopFilterStore.getState().resetFilters();
  vi.spyOn(window, "matchMedia").mockImplementation((media) => ({
    media,
    matches: width <= Number(/max-width:\s*([\d.]+)px/.exec(media)?.[1]),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    addListener: vi.fn(),
    removeListener: vi.fn(),
  }));
  render(
    <QueryClientProvider client={new QueryClient()}>
      <button
        type="button"
        data-develop-filter-anchor
        onClick={() =>
          useDevelopFilterStore.getState().setDevelopFilterOpen(true)
        }
      >
        Filter
      </button>
      <DevelopFilterBox />
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByRole("button", { name: "Filter" }));
  await screen.findByRole("tablist");
}

describe("Dataset AI filter prompt", () => {
  it.each([1440, 390])(
    "names a filterable column from this dataset at %i px",
    async (width) => {
      fixture.columns = [
        column("rating", { origin_type: "evaluation" }),
        column("question"),
        column("expected_answer"),
      ];
      await openFilter(width);
      expect(
        screen.getByPlaceholderText("e.g. question is empty"),
      ).toBeVisible();
    },
  );

  it("does not suggest a column from outside the dataset", async () => {
    fixture.columns = [column("rating", { origin_type: "evaluation" })];
    await openFilter(390);
    expect(
      screen.getByPlaceholderText("e.g. rows with an empty column"),
    ).toBeVisible();
  });
});
