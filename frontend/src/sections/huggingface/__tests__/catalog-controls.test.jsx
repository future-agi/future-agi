import { createElement } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { endpoints } from "src/utils/axios";
import HuggingFaceView from "../HuggingFaceView";

const mode = vi.hoisted(() => ({ prototype: false, curatedShown: true }));
const http = vi.hoisted(() => ({ post: vi.fn() }));
vi.mock("src/utils/prototype", async (importOriginal) => ({
  ...(await importOriginal()),
  isPrototypeMode: () => mode.prototype,
}));
vi.mock("src/launch/launchSwitch", async (importOriginal) => ({
  ...(await importOriginal()),
  isSurfaceShown: (id) => id !== "hf.curated" || mode.curatedShown,
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const real = await importOriginal();
  return { ...real, default: { ...real.default, post: http.post } };
});
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useCapabilities: () => ({
    data: { features: { huggingface_import: { allowed: true } } },
    isLoading: false,
    isError: false,
    refetch: vi.fn(),
  }),
}));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: () => {},
}));
vi.mock("src/components/custom-pagination/PaginationBox", () => ({
  default: ({ onPageChange }) => (
    <button onClick={() => onPageChange(2)}>Next page</button>
  ),
}));

const ordinary = { id: "fixture/ordinary", curated: false, license: null };
const benchmark = { id: "fixture/benchmark", curated: true, license: "mit" };
const lastBody = () =>
  http.post.mock.calls
    .filter(([url]) => url === endpoints.huggingFace.list)
    .at(-1)?.[1];
const cards = () =>
  screen.getAllByTestId("hf-item").map((card) => card.dataset.repo);

beforeEach(() => {
  mode.curatedShown = true;
  mode.prototype = false;
  http.post.mockReset().mockImplementation((url, body) =>
    Promise.resolve({
      data: {
        result: {
          datasets: body.curated_first
            ? [benchmark, ordinary]
            : [ordinary, benchmark],
          total_datasets: 60,
        },
      },
    }),
  );
});

function mount() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
  const view = render(
    createElement(
      QueryClientProvider,
      { client },
      createElement(HuggingFaceView),
    ),
  );
  return () => {
    view.unmount();
    client.clear();
  };
}

describe("Hugging Face catalog controls", () => {
  it.each([false, true])(
    "requests curated ordering and renders server order (prototype=%s)",
    async (prototype) => {
      mode.prototype = prototype;
      const dispose = mount();
      try {
        await waitFor(() =>
          expect(lastBody()).toMatchObject({ curated_first: false }),
        );
        await waitFor(() =>
          expect(cards()).toEqual([ordinary.id, benchmark.id]),
        );
        const toggle = screen.getByRole("checkbox", {
          name: "Curated benchmarks first",
        });
        expect(toggle).not.toBeChecked();
        expect(
          screen.getByText("Ranks benchmarks first on each results page."),
        ).toBeInTheDocument();
        const initialFilters = lastBody().filter_params;
        fireEvent.click(toggle);
        await waitFor(() =>
          expect(lastBody()).toMatchObject({
            curated_first: true,
            filter_params: initialFilters,
          }),
        );
        await waitFor(() =>
          expect(cards()).toEqual([benchmark.id, ordinary.id]),
        );
        expect(toggle).toBeChecked();
        expect(
          within(screen.getAllByTestId("hf-item")[0]).getByText("Benchmark"),
        ).toBeInTheDocument();
        expect(
          within(screen.getAllByTestId("hf-item")[0]).getByText("licence mit"),
        ).toBeInTheDocument();
        expect(
          within(screen.getAllByTestId("hf-item")[1]).queryByText("Benchmark"),
        ).not.toBeInTheDocument();
        fireEvent.click(screen.getByRole("button", { name: "Next page" }));
        await waitFor(() =>
          expect(lastBody()).toMatchObject({
            curated_first: true,
            filter_params: { page_number: 1 },
          }),
        );
        fireEvent.click(toggle);
        await waitFor(() =>
          expect(lastBody()).toMatchObject({
            curated_first: false,
            filter_params: { page_number: 0 },
          }),
        );
        await waitFor(() =>
          expect(cards()).toEqual([ordinary.id, benchmark.id]),
        );
      } finally {
        dispose();
      }
    },
  );

  it("keeps ordering disabled when the surface is hidden", async () => {
    mode.curatedShown = false;
    const dispose = mount();
    try {
      await waitFor(() =>
        expect(lastBody()).toMatchObject({ curated_first: false }),
      );
      expect(
        screen.queryByRole("checkbox", { name: "Curated benchmarks first" }),
      ).not.toBeInTheDocument();
      expect(screen.getByPlaceholderText("Search")).toBeInTheDocument();
      expect(screen.getByText("Sort: Trending")).toBeInTheDocument();
    } finally {
      dispose();
    }
  });
});
