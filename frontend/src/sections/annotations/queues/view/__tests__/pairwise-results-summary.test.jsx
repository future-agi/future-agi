import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, userEvent, within } from "src/utils/test-utils";
import axios from "src/utils/axios";
import PairwiseResultsSummary from "../pairwise-results-summary";

const mocks = vi.hoisted(() => ({ navigate: vi.fn() }));
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => mocks.navigate,
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn(), post: vi.fn() },
}));

const RESULTS = "/model-hub/annotation-queues/queue-1/items/pairwise-results/";

// pairwise-results as the server answers it.
const answer = ({ votes, pairs = [], count = pairs.length }) => {
  const total = votes.A + votes.B + votes.tie;
  const rate = (value) => (total ? value / total : 0);
  return {
    data: {
      status: true,
      result: {
        pairs,
        count,
        page: 1,
        limit: 20,
        overall: {
          total_votes: total,
          tallies: votes,
          win_rates: {
            A: rate(votes.A),
            B: rate(votes.B),
            tie: rate(votes.tie),
          },
        },
      },
    },
  };
};
const pair = (id, votes) => ({
  id,
  source_a: { source_type: "dataset_row", source_id: `${id}-a` },
  source_b: { source_type: "trace", source_id: `${id}-b`, project_id: "p" },
  status: "completed",
  tallies: votes,
  total_votes: votes.A + votes.B + votes.tie,
});

const mount = (props) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <PairwiseResultsSummary queueId="queue-1" {...props} />
    </QueryClientProvider>,
  );
const rowTexts = (table) =>
  within(table)
    .getAllByRole("row")
    .slice(1)
    .map((row) => row.textContent);

beforeEach(() => vi.clearAllMocks());

describe("pairwise results", () => {
  it("shows the votes in all and for each pair, and opens a pair", async () => {
    const user = userEvent.setup();
    axios.get.mockResolvedValue(
      answer({
        votes: { A: 2, B: 1, tie: 1 },
        pairs: [
          pair("item-1", { A: 2, B: 0, tie: 0 }),
          pair("item-2", { A: 0, B: 1, tie: 1 }),
        ],
      }),
    );
    mount({ canViewSubmissions: true });

    const overall = await screen.findByRole("table", {
      name: "Pairwise results",
    });
    expect(rowTexts(overall)).toEqual(["A250%", "B125%", "Tie125%"]);
    const pairs = screen.getByRole("table", { name: "Results by pair" });
    expect(rowTexts(pairs)[1]).toContain("011");
    expect(axios.get).toHaveBeenCalledWith(RESULTS, {
      params: { page: 1, limit: 20 },
    });

    await user.click(within(pairs).getAllByRole("button", { name: "Open" })[1]);
    expect(mocks.navigate).toHaveBeenCalledWith(
      "/dashboard/annotations/queues/queue-1/annotate?itemId=item-2&mode=review",
    );
  });

  it("claims no win rate before the first vote", async () => {
    axios.get.mockResolvedValue(answer({ votes: { A: 0, B: 0, tie: 0 } }));
    mount();

    const overall = await screen.findByRole("table", {
      name: "Pairwise results",
    });
    expect(rowTexts(overall)).toEqual(["A0N/A", "B0N/A", "Tie0N/A"]);
  });

  it("pages through the pairs of a long queue", async () => {
    const user = userEvent.setup();
    axios.get.mockResolvedValue(
      answer({
        votes: { A: 1, B: 0, tie: 0 },
        pairs: [pair("item-1", { A: 1, B: 0, tie: 0 })],
        count: 41,
      }),
    );
    mount();

    await user.click(await screen.findByRole("button", { name: "Next pairs" }));

    expect(screen.getByText("2 / 3")).toBeInTheDocument();
    expect(axios.get).toHaveBeenLastCalledWith(RESULTS, {
      params: { page: 2, limit: 20 },
    });
    // An annotator does not open the votes of others.
    expect(screen.queryByRole("button", { name: "Open" })).toBeNull();
  });

  it("shows a failed read as a failure and reads again on request", async () => {
    const user = userEvent.setup();
    axios.get.mockRejectedValueOnce({ statusCode: 500 });
    axios.get.mockResolvedValue(answer({ votes: { A: 1, B: 0, tie: 0 } }));
    mount();

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn't load pairwise results.",
    );
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText("Total votes: 1")).toBeInTheDocument();
  });
});
