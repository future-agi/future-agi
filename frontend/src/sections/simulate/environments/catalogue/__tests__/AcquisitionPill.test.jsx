import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render as baseRender,
  screen,
  within,
} from "src/utils/test-utils";

const useHarnessCatalogueMock = vi.hoisted(() => vi.fn());

vi.mock("src/api/harness/releases", () => ({
  useHarnessCatalogue: (...args) => useHarnessCatalogueMock(...args),
}));

const { default: AcquisitionPill } = await import("../AcquisitionPill");

const renderPill = (props = {}) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return baseRender(
    <QueryClientProvider client={client}>
      <AcquisitionPill {...props} />
    </QueryClientProvider>,
  );
};

describe("AcquisitionPill", () => {
  beforeEach(() => {
    useHarnessCatalogueMock.mockReset();
  });

  it("returns null when no acquisitions are active", () => {
    useHarnessCatalogueMock.mockReturnValue({ data: { results: [] } });
    const { container } = renderPill();
    expect(container.firstChild).toBeNull();
  });

  it("shows unified '1 importing' for a single upstream prepare and selects it on click", () => {
    const entry = {
      entry_key: "hub:upstream/sample",
      name: "Sample Upstream",
      acquisition: {
        kind: "upstream_prepare",
        id: "pin-1",
        state: "materializing",
        stale: false,
      },
    };
    useHarnessCatalogueMock.mockReturnValue({ data: { results: [entry] } });
    const onSelectEntry = vi.fn();

    renderPill({ onSelectEntry });

    const pill = screen.getByTestId("acquisition-pill");
    expect(pill).toHaveTextContent("1 importing");
    fireEvent.click(pill);
    expect(onSelectEntry).toHaveBeenCalledWith(entry);
  });

  it("shows unified '2 importing' and menu labels across mixed benchmark and upstream items", () => {
    const upstreamEntry = {
      entry_key: "hub:upstream/sample",
      name: "Sample Upstream",
      acquisition: {
        kind: "upstream_prepare",
        id: "pin-1",
        state: "materializing",
        stale: false,
      },
    };
    const certifyingEntry = {
      entry_key: "hub:upstream/cert",
      name: "Certifying Env",
      acquisition: {
        kind: "upstream_prepare",
        id: "pin-2",
        state: "certifying",
        stale: false,
      },
    };
    const failedUpstream = {
      entry_key: "hub:upstream/broken",
      name: "Broken Upstream",
      acquisition: {
        kind: "upstream_prepare",
        id: "pin-3",
        state: "failed",
        stale: false,
      },
    };
    const failedBenchmark = {
      entry_key: "public_benchmark:tau",
      name: "Tau Bench",
      acquisition: {
        kind: "benchmark_import",
        id: "imp-1",
        state: "failed",
        stale: false,
      },
    };

    useHarnessCatalogueMock.mockReturnValue({
      data: {
        results: [
          upstreamEntry,
          certifyingEntry,
          failedUpstream,
          failedBenchmark,
        ],
      },
    });
    const onSelectEntry = vi.fn();

    renderPill({ onSelectEntry });

    const pill = screen.getByTestId("acquisition-pill");
    expect(pill).toHaveTextContent("2 importing");

    fireEvent.click(pill);
    const menu = screen.getByRole("menu");
    expect(within(menu).getByText("Importing…")).toBeInTheDocument();
    expect(within(menu).getByText("Certifying…")).toBeInTheDocument();
    expect(within(menu).getAllByText("Import failed")).toHaveLength(2);
    expect(within(menu).queryByText("Preparing…")).toBeNull();
    expect(within(menu).queryByText("Prepare failed")).toBeNull();

    fireEvent.click(within(menu).getByText("Broken Upstream"));
    expect(onSelectEntry).toHaveBeenCalledWith(failedUpstream);
  });

  it("shows unified failed summary when only failed acquisitions remain", () => {
    useHarnessCatalogueMock.mockReturnValue({
      data: {
        results: [
          {
            entry_key: "hub:upstream/a",
            name: "Env A",
            acquisition: {
              kind: "upstream_prepare",
              state: "failed",
              stale: false,
            },
          },
          {
            entry_key: "public_benchmark:b",
            name: "Bench B",
            acquisition: {
              kind: "benchmark_import",
              state: "failed",
              stale: false,
            },
          },
        ],
      },
    });

    renderPill();
    expect(screen.getByTestId("acquisition-pill")).toHaveTextContent(
      "2 failed",
    );
  });
});
