import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  QueryClient,
  QueryClientProvider,
  focusManager,
} from "@tanstack/react-query";
import { act, render, screen, userEvent, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import AnnotateWorkspaceView from "../annotate/annotate-workspace-view";
import { swapSides } from "../annotate/blindSides";

// A pairwise review of an experiment: "A" is stored for the review's first run
// and "B" for its second, whichever of them stands first on the page.

const state = vi.hoisted(() => ({
  params: null,
  navigate: vi.fn(),
  listen: vi.fn(() => () => {}),
}));

vi.mock("react-router-dom", async (original) => ({
  ...(await original()),
  useParams: () => ({ queueId: "queue-1" }),
  useNavigate: () => state.navigate,
  useSearchParams: () => [state.params, vi.fn()],
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "user-1" } }),
}));
vi.mock("src/hooks/use-socket", () => ({
  useSocket: () => ({ addMessageListener: state.listen }),
}));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: vi.fn(), post: vi.fn() },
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
  name: "Quality review",
  status: "active",
  auto_assign: true,
  annotations_required: 1,
  requires_review: false,
  viewer_role: "manager",
  viewer_roles: ["manager"],
  annotators: [],
  labels: [],
};
// The preference label as QueueLabelDetailSerializer sends it.
const LABEL = {
  id: "queue-label-1",
  label_id: "label-1",
  name: "Overall preference",
  type: "categorical",
  settings: {
    kind: "pairwise",
    options: [{ label: "A" }, { label: "Tie" }, { label: "B" }],
    multi_choice: false,
    rule_prompt: "",
    auto_annotate: false,
    strategy: null,
  },
  description: null,
  allow_notes: false,
  required: true,
  order: 0,
};
// A second label that a manager added to the queue, with an A and a B of its own.
const GRADE = {
  ...LABEL,
  id: "queue-label-2",
  label_id: "label-2",
  name: "Grade",
  settings: {
    options: [{ label: "A" }, { label: "B" }, { label: "C" }],
    multi_choice: false,
    rule_prompt: "",
    auto_annotate: false,
    strategy: null,
  },
  order: 1,
};
const OUTPUTS = { A: "four", B: "five" };
// annotate-detail of the item; `review_content` is what
// test_a_reviewer_sees_both_answers_of_a_pairwise_review
// (model_hub/tests/test_experiment_review_items.py) reads back.
const detail = (left, stored, labels) => ({
  item: {
    id: "item-1",
    source_type: "dataset_row",
    status: stored ? "completed" : "pending",
    workflow_status: stored ? "completed" : "pending",
    review_status: null,
    review_notes: null,
    assigned_users: [],
    source_content: {
      type: "dataset_row",
      dataset_name: "Golden set",
      row_order: 0,
      fields: {},
    },
    source_preview: {},
    review_content: {
      input: { question: "2+2" },
      expected: null,
      mode: "pairwise",
      candidates: [left, left === "A" ? "B" : "A"].map((side, i) => ({
        slot: i + 1,
        side,
        status: "completed",
        output: OUTPUTS[side],
      })),
    },
  },
  queue: { id: "queue-1", name: QUEUE.name, status: "active" },
  labels,
  // As ScoreSerializer sends them.
  annotations: stored
    ? labels.map((label) => ({
        id: `score-of-${label.label_id}`,
        label_id: label.label_id,
        label_name: label.name,
        label_type: label.type,
        label_settings: label.settings,
        annotator: "user-1",
        annotator_name: "Me",
        value: { selected: [stored] },
        value_history: [],
        created_at: "2026-01-05T09:00:00Z",
        updated_at: "2026-01-05T09:00:00Z",
      }))
    : [],
  review_comments: [],
  review_threads: [],
  existing_notes: "",
  span_notes: [],
  span_notes_source_id: null,
  progress: { total: 1, completed: 0, current_position: 1, user_progress: {} },
  next_item_id: null,
  prev_item_id: null,
});

async function open(left, stored, labels = [LABEL]) {
  const shown = detail(left, stored, labels);
  state.params = new URLSearchParams("itemId=item-1&mode=annotate");
  axios.get.mockImplementation(async (url) => {
    if (/annotate-detail/.test(url))
      return { data: { status: true, result: shown } };
    if (/\/annotations\//.test(url))
      return { data: { status: true, result: shown.annotations } };
    if (url.includes("/progress/")) return { data: { result: { total: 1 } } };
    if (url.includes("/discussion/")) return { data: { result: {} } };
    return { data: QUEUE };
  });
  axios.post.mockResolvedValue({ data: { status: true, result: {} } });
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <AnnotateWorkspaceView />
    </QueryClientProvider>,
  );
  const heads = await screen.findAllByText(/^Response [AB]$/);
  return heads.map((head) => [
    head.textContent,
    head.parentElement.textContent.replace(head.textContent, ""),
  ]);
}

const CHOICES = LABEL.settings.options.map((option) => option.label);
const choice = (name) => screen.getAllByRole("radio")[CHOICES.indexOf(name)];
// The choices of the second label stand below those of the first.
const grade = (name) =>
  screen.getAllByRole("radio")[
    CHOICES.length +
      GRADE.settings.options.findIndex((option) => option.label === name)
  ];
const submitted = () =>
  axios.post.mock.calls.find(([url]) => /annotations\/submit/.test(url))?.[1]
    .annotations;

beforeEach(() => vi.clearAllMocks());

describe("the letters of a blind review", () => {
  it.each([
    ["A", "A"],
    ["B", "B"],
  ])(
    "go by the place: with run %s first, choosing A stores %s",
    async (left, stored) => {
      const user = userEvent.setup();
      const second = left === "A" ? "B" : "A";
      expect(await open(left)).toEqual([
        ["Response A", expect.stringContaining(OUTPUTS[left])],
        ["Response B", expect.stringContaining(OUTPUTS[second])],
      ]);

      await user.click(screen.getByText("A"));
      await user.click(screen.getByRole("button", { name: /^Submit/ }));

      await waitFor(() =>
        expect(submitted()).toEqual([
          { label_id: "label-1", value: { selected: [stored] } },
        ]),
      );
    },
  );

  it.each([
    ["A", "B", "B"],
    ["B", "B", "A"],
    ["B", "A", "B"],
    ["B", "Tie", "Tie"],
  ])(
    "show an earlier answer where that run stands: run %s first, %s stored, %s shown",
    async (left, stored, shown) => {
      await open(left, stored);
      await waitFor(() => expect(choice(shown)).toBeChecked());
      CHOICES.filter((name) => name !== shown).forEach((name) =>
        expect(choice(name)).not.toBeChecked(),
      );
    },
  );

  it("store the A of another label as it was chosen", async () => {
    const user = userEvent.setup();
    await open("B", null, [LABEL, GRADE]);

    await user.click(choice("A"));
    await user.click(grade("A"));
    await user.click(screen.getByRole("button", { name: /^Submit/ }));

    await waitFor(() =>
      expect(submitted()).toEqual([
        { label_id: "label-1", value: { selected: ["B"] } },
        { label_id: "label-2", value: { selected: ["A"] } },
      ]),
    );
  });

  it("show the stored A of another label as it is", async () => {
    await open("B", "A", [LABEL, GRADE]);
    await waitFor(() => expect(choice("B")).toBeChecked());
    expect(grade("A")).toBeChecked();
    expect(grade("B")).not.toBeChecked();
  });

  it("keep an unsaved answer when a label is added to the queue", async () => {
    const user = userEvent.setup();
    await open("B");
    await user.click(choice("A"));

    const served = axios.get.getMockImplementation();
    const later = detail("B", null, [LABEL, GRADE]);
    axios.get.mockImplementation(async (url) =>
      /annotate-detail/.test(url)
        ? { data: { status: true, result: later } }
        : served(url),
    );
    // Back in the tab: the item is read again.
    act(() => {
      focusManager.setFocused(false);
      focusManager.setFocused(true);
    });
    await waitFor(() => expect(screen.getAllByRole("radio")).toHaveLength(6));
    focusManager.setFocused(undefined);

    expect(choice("A")).toBeChecked();
  });

  it("exchanges the earlier values too, in both stored forms", () => {
    const [list, keyed, text] = swapSides([
      {
        value: { selected: ["A"] },
        value_history: [{ value: { selected: ["B"] }, at: "2026-01-05" }],
      },
      {
        value: { selected: ["Tie"] },
        value_history: { 0: { value: { selected: ["A"] } } },
      },
      { value: { text: "A" } },
    ]);
    expect(list.value.selected).toEqual(["B"]);
    expect(list.value_history).toEqual([
      { value: { selected: ["A"] }, at: "2026-01-05" },
    ]);
    expect(keyed.value.selected).toEqual(["Tie"]);
    expect(keyed.value_history[0].value.selected).toEqual(["B"]);
    expect(text).toEqual({ value: { text: "A" } });
  });
});
