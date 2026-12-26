import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import AnnotateWorkspaceView from "../annotate/annotate-workspace-view";
import QueueDetailView from "../view/queue-detail-view";

const state = vi.hoisted(() => ({
  params: null,
  user: { id: "user-1" },
  listen: vi.fn(() => () => {}),
}));

vi.mock("react-router-dom", async (original) => ({
  ...(await original()),
  useParams: () => ({ queueId: "queue-1" }),
  useNavigate: () => vi.fn(),
  useSearchParams: () => [state.params, vi.fn()],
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

// What the app's axios rejects with: the server's error envelope and the
// status (futureagi/tests/test_missing_queue_and_agent_answers.py).
const refusal = (statusCode, type, message) => ({
  status: false,
  type,
  code: type,
  detail: message,
  message,
  error: message,
  result: message,
  statusCode,
});
const NO_QUEUE = {
  ...refusal(404, "not_found", "No AnnotationQueue matches the given query."),
  code: "error",
};
const NO_ITEM = refusal(404, "not_found", "Queue item not found.");
const SERVER_ERROR = refusal(500, "server_error", "Internal server error");

const QUEUE = {
  id: "queue-1",
  name: "Support answers",
  mode: "standard",
  status: "active",
  auto_assign: true,
  annotations_required: 1,
  requires_review: false,
  viewer_role: "annotator",
  viewer_roles: ["annotator"],
  annotators: [],
  labels: [],
};

let queueAnswer;
let client;
const queueReads = () =>
  axios.get.mock.calls.filter(
    ([url]) => url === "/model-hub/annotation-queues/queue-1/",
  ).length;

function mount(Page, params = "") {
  state.params = new URLSearchParams(params);
  axios.get.mockImplementation(async (url) => {
    if (url === "/model-hub/annotation-queues/queue-1/") return queueAnswer();
    if (url.includes("/annotate-detail/")) throw NO_ITEM;
    // Without the queue nothing under it can be read either.
    throw NO_QUEUE;
  });
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <Page />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  queueAnswer = () => {
    throw NO_QUEUE;
  };
});

describe("a queue that cannot be opened", () => {
  it.each([
    ["the annotate page", AnnotateWorkspaceView, ""],
    ["the annotate page of an item", AnnotateWorkspaceView, "itemId=item-1"],
    ["the queue's own page", QueueDetailView, ""],
  ])("%s says so and leads back to the queues", async (_, Page, params) => {
    mount(Page, params);

    expect(await screen.findByText("Queue not found")).toBeVisible();
    expect(screen.getByRole("alert")).toHaveTextContent(
      /deleted, or it isn't shared with you/,
    );
    expect(
      screen.getByRole("link", { name: "Back to queues" }),
    ).toHaveAttribute("href", "/dashboard/annotations/queues");
    expect(
      screen.queryByRole("button", { name: "Try again" }),
    ).not.toBeInTheDocument();
    expect(queueReads()).toBe(1);
  });

  it("offers to try again after a failed load, and opens once it works", async () => {
    const user = userEvent.setup();
    queueAnswer = () => {
      throw SERVER_ERROR;
    };
    mount(AnnotateWorkspaceView, "itemId=item-1");
    expect(await screen.findByText("Couldn't load this queue")).toBeVisible();

    queueAnswer = () => ({ data: QUEUE });
    await user.click(screen.getByRole("button", { name: "Try again" }));

    // The queue opens; its item was deleted, which has a screen of its own.
    expect(
      await screen.findByRole("heading", { name: "Item not found" }),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Back to Queue" })).toBeVisible();
  });

  it("says so when the queue is deleted while its page is open", async () => {
    queueAnswer = () => ({ data: QUEUE });
    mount(AnnotateWorkspaceView, "itemId=item-1");
    expect(
      await screen.findByRole("heading", { name: "Item not found" }),
    ).toBeVisible();

    queueAnswer = () => {
      throw NO_QUEUE;
    };
    await client.refetchQueries({ type: "active" });

    await waitFor(() =>
      expect(screen.getByText("Queue not found")).toBeVisible(),
    );
  });
});
