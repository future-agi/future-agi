import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import AnnotateWorkspaceView from "../annotate/annotate-workspace-view";

const state = vi.hoisted(() => ({
  params: null,
  user: { id: "user-1" },
  navigate: vi.fn(),
  snackbar: vi.fn(),
  listen: vi.fn(() => () => {}),
}));

vi.mock("react-router-dom", async (original) => ({
  ...(await original()),
  useParams: () => ({ queueId: "queue-1" }),
  useNavigate: () => state.navigate,
  useSearchParams: () => [state.params, vi.fn()],
}));
vi.mock("notistack", async (original) => ({
  ...(await original()),
  enqueueSnackbar: state.snackbar,
  useSnackbar: () => ({ enqueueSnackbar: state.snackbar }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: state.user }),
}));
vi.mock("src/hooks/use-socket", () => ({
  useSocket: () => ({ addMessageListener: state.listen }),
}));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/sections/common/CellMarkdown", () => ({
  default: ({ text }) => <div>{text}</div>,
}));
vi.mock("../annotate/content-panel", () => ({
  default: ({ item }) => <div data-testid="content">{item?.id}</div>,
}));
vi.mock("../annotate/discussion-panel", () => ({
  CollaborationDrawer: () => null,
}));
vi.mock("../annotate/resizable-split", () => ({
  default: ({ left, right }) => (
    <>
      {left}
      {right}
    </>
  ),
}));

const QUEUE = {
  id: "queue-1",
  name: "Compare answers",
  mode: "pairwise",
  status: "active",
  auto_assign: true,
  annotations_required: 1,
  requires_review: false,
  viewer_role: "annotator",
  viewer_roles: ["annotator"],
  annotators: [],
  labels: [],
};
const vote = (annotator, name, choice, comment = "") => ({
  id: `vote-${annotator}`,
  annotator,
  annotator_name: name,
  annotator_email: `${name}@example.com`,
  choice,
  comment,
  created_at: "2026-01-05T09:00:00Z",
  updated_at: "2026-01-05T09:00:00Z",
});
// annotate-detail of a pair, as AnnotateDetailSerializer returns it.
const detail = (id, { votes = [], ...item } = {}) => ({
  pairwise_votes: votes,
  pairwise_vote_refusal: null,
  item: {
    id,
    source_type: "pairwise",
    status: "pending",
    workflow_status: "pending",
    review_status: null,
    review_notes: null,
    assigned_users: [],
    source_content: {
      type: "pairwise",
      source_a: { source_type: "dataset_row", source_id: "row-a" },
      source_b: { source_type: "dataset_row", source_id: "row-b" },
    },
    source_preview: {},
    ...item,
  },
  queue: {
    id: "queue-1",
    name: QUEUE.name,
    status: "active",
    instructions: "Prefer the shorter answer",
  },
  labels: [],
  annotations: [],
  review_comments: [],
  review_threads: [],
  existing_notes: "",
  span_notes: [],
  span_notes_source_id: null,
  progress: { total: 2, completed: 0, current_position: 1, user_progress: {} },
  next_item_id: "item-2",
  prev_item_id: null,
});

let queue;
let details;
const submitUrl = (id) =>
  `/model-hub/annotation-queues/queue-1/items/${id}/pairwise/submit/`;

function mount(params) {
  state.params = new URLSearchParams(params);
  axios.get.mockImplementation(async (url) => {
    const item = /items\/([^/]+)\/annotate-detail/.exec(url)?.[1];
    if (item) return { data: { status: true, result: details[item] } };
    if (url.includes("/progress/")) return { data: { result: { total: 2 } } };
    if (url.includes("/discussion/")) return { data: { result: {} } };
    return { data: queue };
  });
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <AnnotateWorkspaceView />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  queue = { ...QUEUE };
  details = { "item-1": detail("item-1"), "item-2": detail("item-2") };
});

describe("voting on a pair", () => {
  it("saves the vote with its reason in one request and opens the next pair", async () => {
    const user = userEvent.setup();
    axios.post.mockResolvedValue({
      data: {
        status: true,
        result: {
          id: "vote-1",
          choice: "B",
          comment: "Shorter",
          review_count: 1,
          status: "completed",
          next_item: { id: "item-2", source_type: "pairwise" },
        },
      },
    });
    mount("itemId=item-1&mode=annotate");
    expect(await screen.findByText("Prefer the shorter answer")).toBeVisible();

    await user.type(screen.getByLabelText("Comment"), "Shorter");
    await user.click(screen.getByRole("button", { name: "B is better" }));

    // No label answers and no separate request to complete the item.
    expect(axios.post).toHaveBeenCalledExactlyOnceWith(submitUrl("item-1"), {
      choice: "B",
      comment: "Shorter",
      exclude: ["item-1"],
    });
    await waitFor(() =>
      expect(screen.getByTestId("content")).toHaveTextContent("item-2"),
    );
    // The reason belongs to the pair it was written for.
    expect(screen.getByLabelText("Comment")).toHaveValue("");
    expect(state.snackbar).toHaveBeenCalledWith(
      "Saved. Moved to next item.",
      expect.anything(),
    );
  });

  it("returns to the queue after the last pair", async () => {
    const user = userEvent.setup();
    axios.post.mockResolvedValue({
      data: { result: { id: "vote-1", choice: "tie", next_item: null } },
    });
    mount("itemId=item-1&mode=annotate");

    await user.click(await screen.findByRole("button", { name: "Tie" }));

    await waitFor(() =>
      expect(state.navigate).toHaveBeenCalledWith(
        "/dashboard/annotations/queues/queue-1",
      ),
    );
  });

  it("keeps the reason when the vote is refused", async () => {
    const user = userEvent.setup();
    axios.post.mockRejectedValue({
      statusCode: 409,
      result: "Item is reserved by another annotator.",
    });
    mount("itemId=item-1&mode=annotate");

    await user.type(await screen.findByLabelText("Comment"), "Clearer");
    await user.click(screen.getByRole("button", { name: "A is better" }));

    await waitFor(() =>
      expect(state.snackbar).toHaveBeenCalledWith(
        "Item is reserved by another annotator.",
        expect.anything(),
      ),
    );
    expect(screen.getByLabelText("Comment")).toHaveValue("Clearer");
    expect(screen.getByRole("button", { name: "A is better" })).toBeEnabled();
  });

  it("shows an earlier vote and the changes a reviewer asked for", async () => {
    queue.requires_review = true;
    details["item-1"] = detail("item-1", {
      votes: [vote("user-1", "me", "A", "Clearer")],
      status: "in_progress",
      review_status: "rejected",
      review_notes: "Please say why",
    });
    mount("itemId=item-1&mode=annotate");

    expect(
      await screen.findByText("Your saved vote: A is better"),
    ).toBeVisible();
    expect(screen.getByLabelText("Comment")).toHaveValue("Clearer");
    expect(screen.getByText("Please say why")).toBeVisible();
    expect(screen.getByRole("button", { name: "A is better" })).toBeEnabled();
  });

  it("saves a changed reason when the same result is chosen again", async () => {
    const user = userEvent.setup();
    details["item-1"] = detail("item-1", {
      votes: [vote("user-1", "me", "A", "Clearer")],
    });
    axios.post.mockResolvedValue({
      data: { result: { id: "vote-user-1", choice: "A", next_item: null } },
    });
    mount("itemId=item-1&mode=annotate");

    const chosen = await screen.findByRole("button", {
      name: "A is better",
      pressed: true,
    });
    await user.type(screen.getByLabelText("Comment"), " wording");
    await user.click(chosen);

    expect(axios.post).toHaveBeenCalledExactlyOnceWith(
      submitUrl("item-1"),
      expect.objectContaining({ choice: "A", comment: "Clearer wording" }),
    );
  });

  it("takes no change while the vote waits for review", async () => {
    queue.requires_review = true;
    details["item-1"] = detail("item-1", {
      votes: [vote("user-1", "me", "A")],
      status: "in_progress",
      review_status: "pending_review",
    });
    mount("itemId=item-1&mode=annotate");

    expect(
      await screen.findByText(/This item is waiting for review/),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "B is better" })).toBeDisabled();
  });

  it("says why the server would refuse a vote, and takes none", async () => {
    details["item-1"] = {
      ...detail("item-1"),
      pairwise_vote_refusal:
        "This pair already has the required number of reviews.",
    };
    mount("itemId=item-1&mode=annotate");

    expect(
      await screen.findByText(
        "This pair already has the required number of reviews.",
      ),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Tie" })).toBeDisabled();
  });
});

describe("reviewing a pair", () => {
  beforeEach(() => {
    queue.requires_review = true;
    queue.viewer_role = "reviewer";
    queue.viewer_roles = ["reviewer"];
  });

  const pending = (votes) =>
    detail("item-1", {
      votes,
      status: "in_progress",
      review_status: "pending_review",
    });

  it("shows every vote and sends the decision", async () => {
    const user = userEvent.setup();
    details["item-1"] = pending([
      vote("user-2", "Ada", "A", "Clearer"),
      vote("user-3", "Bo", "tie"),
    ]);
    axios.post.mockResolvedValue({
      data: { result: { reviewed_item_id: "item-1", next_item: null } },
    });
    mount("itemId=item-1&mode=review");

    const votes = await screen.findAllByTestId("pairwise-vote");
    expect(votes.map((entry) => entry.textContent)).toEqual([
      "AdaA is betterClearer",
      "BoTie",
    ]);
    expect(
      screen.getByRole("button", { name: "Request changes" }),
    ).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Approve" }));

    expect(axios.post).toHaveBeenCalledWith(
      "/model-hub/annotation-queues/queue-1/items/item-1/review/",
      { action: "approve", notes: "", label_comments: [] },
    );
  });

  it("does not offer a decision on the reviewer's own vote", async () => {
    details["item-1"] = pending([vote("user-1", "me", "A")]);
    mount("itemId=item-1&mode=review");

    expect(await screen.findByTestId("pairwise-vote")).toBeVisible();
    expect(screen.getByText(/review actions\s+are unavailable/)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
  });
});
