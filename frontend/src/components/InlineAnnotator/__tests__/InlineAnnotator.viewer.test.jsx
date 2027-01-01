/* eslint-disable react/prop-types */
// What opening a session asks the server, and what a Viewer may press there.
// The queue answer is the one the for-source route gives
// (futureagi/model_hub/tests/test_annotation_queues_ch_sources.py,
// TestForSourceSessionLabels), read through the real hook.
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { annotationQueueEndpoints } from "src/api/annotation-queues/annotation-queues";
import axios from "src/utils/axios";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import InlineAnnotator from "../InlineAnnotator";

const { scores } = vi.hoisted(() => ({ scores: { list: [] } }));

vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn(), get: vi.fn() },
}));
vi.mock("src/api/scores/scores", () => ({
  useScoresForSource: () => ({ data: scores.list }),
  useBulkCreateScores: () => ({ mutate: vi.fn() }),
}));
vi.mock("src/api/annotation-labels/annotation-labels", () => ({
  useInfiniteAnnotationLabelsList: () => ({ data: { results: [] } }),
  annotationLabelKeys: { all: ["annotation-labels"] },
}));
vi.mock("src/sections/annotations/labels/create-label-drawer", () => ({
  default: () => null,
}));

const SESSION = "858095ba-174e-5b62-a885-8e1b81732aaa";
const PROJECT = "88dacaf7-65cd-4afb-812f-ac6d876ce33e";
const label = (id, name) => ({
  id,
  name,
  type: "text",
  settings: { placeholder: "", min_length: 0, max_length: 500 },
  description: "",
  allow_notes: false,
  required: false,
  order: 0,
});
const entry = ({ queue, ...rest }) => ({
  queue: {
    id: "35e2cd47-8c35-4b75-92e5-7e9db42de420",
    name: "Default - hand-support",
    instructions: "",
    is_default: true,
    ...queue,
  },
  item: null,
  labels: [],
  existing_scores: {},
  existing_notes: "",
  existing_label_notes: {},
  span_notes: [],
  span_notes_source_id: null,
  ...rest,
});
const QUALITY = label("0b7fb9b6-19a5-4f1e-8df0-3a0f0c3a1d01", "Quality");
const TONE = label("0b7fb9b6-19a5-4f1e-8df0-3a0f0c3a1d02", "Tone");
const savedScore = {
  id: "score-1",
  label_id: QUALITY.id,
  label_name: "Quality",
  label_type: "text",
  label_settings: QUALITY.settings,
  value: { text: "Clear answer" },
  annotator_name: "Asha Rao",
};

const answer = (result) =>
  axios.get.mockResolvedValue({ data: { status: true, result } });
const open = (role) =>
  render(
    <AuthContext.Provider
      value={{ user: {}, authenticated: Boolean(role), role }}
    >
      <InlineAnnotator
        sourceType="trace_session"
        sourceId={SESSION}
        projectId={PROJECT}
      />
    </AuthContext.Provider>,
  );
const addLabel = () => screen.findByRole("button", { name: "Add Label" });

beforeEach(() => {
  axios.get.mockReset();
  axios.post.mockReset();
  scores.list = [];
});

describe("opening a session", () => {
  it.each(["Viewer", "workspace_viewer", "Member", "workspace_member"])(
    "only reads the labels for a %s",
    async (role) => {
      answer([]);
      open(role);

      await addLabel();
      expect(
        screen.getByText("No annotation labels added to this project."),
      ).toBeInTheDocument();
      expect(axios.get).toHaveBeenCalledTimes(1);
      const [url, { params }] = axios.get.mock.calls[0];
      expect(url).toBe(annotationQueueEndpoints.forSource);
      expect(params.project_id).toBe(PROJECT);
      expect(JSON.parse(params.sources)).toEqual([
        { source_type: "trace_session", source_id: SESSION },
      ]);
      expect(axios.post).not.toHaveBeenCalled();
    },
  );

  it("says the labels are unknown, not absent, when the read fails", async () => {
    // As the axios interceptor rejects: the body with the status beside it.
    axios.get.mockRejectedValue({
      status: false,
      message: "The labels could not be read right now.",
      statusCode: 503,
    });
    open("Member");

    expect(
      await screen.findByText("The labels could not be read right now."),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("No annotation labels added to this project."),
    ).toBeNull();
  });

  it("offers the labels of the default queues only, each once", async () => {
    answer([
      entry({ labels: [QUALITY] }),
      // The same source in the agent's default queue, already an item there.
      entry({
        queue: { id: "35e2cd47-8c35-4b75-92e5-7e9db42de421" },
        item: {
          id: "35e2cd47-8c35-4b75-92e5-7e9db42de422",
          status: "pending",
          source_type: "trace_session",
          source_id: SESSION,
        },
        labels: [QUALITY, TONE],
      }),
      entry({
        queue: {
          id: "35e2cd47-8c35-4b75-92e5-7e9db42de423",
          is_default: false,
        },
        labels: [label("0b7fb9b6-19a5-4f1e-8df0-3a0f0c3a1d03", "Audit only")],
      }),
    ]);
    open("Member");

    fireEvent.click(await screen.findByRole("button", { name: "Annotate" }));
    expect(screen.getAllByText("Quality")).toHaveLength(1);
    expect(screen.getByText("Tone")).toBeInTheDocument();
    expect(screen.queryByText("Audit only")).toBeNull();
  });
});

describe("a Viewer in the session window", () => {
  it("reads the saved labels and can't add or change one", async () => {
    scores.list = [savedScore];
    answer([entry({ labels: [QUALITY] })]);
    open("workspace_viewer");

    expect(screen.getByText("Clear answer")).toBeInTheDocument();
    const edit = await screen.findByRole("button", { name: "Edit" });
    expect(edit).toBeDisabled();
    expect(await addLabel()).toBeDisabled();
    expect(
      screen.getByLabelText(
        "Viewers can't add labels. Ask a workspace admin for Member access.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByLabelText(
        "Viewers can't save annotations here. Ask a workspace admin for Member access.",
      ),
    ).toBeInTheDocument();
  });
});

describe("InlineAnnotator viewer permissions", () => {
  const annotator = (canEdit) => (
    <InlineAnnotator
      sourceType="trace_session"
      sourceId={SESSION}
      projectId={PROJECT}
      canEdit={canEdit}
    />
  );

  it("asks for no labels and shows a read-only empty state when canEdit is false", () => {
    render(annotator(false));

    expect(axios.get).not.toHaveBeenCalled();
    expect(axios.post).not.toHaveBeenCalled();
    expect(
      screen.getByText("No annotations on this session yet."),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("No annotation labels added to this project."),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Add Label/i }),
    ).not.toBeInTheDocument();
  });

  it("shows existing scores and notes without write buttons when canEdit is false", () => {
    scores.list = [
      {
        id: "score-1",
        label_id: "quality",
        label_name: "Quality",
        label_type: "star",
        label_settings: { no_of_stars: 5 },
        value: { rating: 4 },
        notes: "Clear and concise answer",
      },
    ];

    render(annotator(false));

    expect(axios.get).not.toHaveBeenCalled();
    expect(axios.post).not.toHaveBeenCalled();
    expect(screen.getByText("Quality")).toBeInTheDocument();
    expect(screen.getByText("★★★★☆")).toBeInTheDocument();
    expect(screen.getByText("Clear and concise answer")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Add Label/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Annotate/i }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Edit/i }),
    ).not.toBeInTheDocument();
  });

  it("loads the labels and reveals write actions once canEdit becomes true", async () => {
    answer([entry({ labels: [QUALITY] })]);
    const { rerender } = render(annotator(false));
    expect(axios.get).not.toHaveBeenCalled();

    rerender(annotator(true));

    expect(
      await screen.findByRole("button", { name: /Annotate/i }),
    ).toBeEnabled();
    expect(screen.getByRole("button", { name: /Add Label/i })).toBeEnabled();
    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(axios.get.mock.calls[0][0]).toBe(annotationQueueEndpoints.forSource);
    expect(axios.post).not.toHaveBeenCalled();
  });
});

describe("somebody who may write", () => {
  it.each([
    "Owner",
    "Admin",
    "Member",
    "workspace_admin",
    "workspace_member",
    undefined,
  ])(
    "gets the default queue when they open Add Label (role %s)",
    async (role) => {
      answer([]);
      axios.post.mockResolvedValue({
        data: { result: { queue: { id: "queue-1" }, labels: [] } },
      });
      open(role);

      const button = await addLabel();
      expect(button).toBeEnabled();
      expect(screen.queryByLabelText(/^Viewers can't/)).toBeNull();
      expect(axios.post).not.toHaveBeenCalled();
      fireEvent.click(button);
      await waitFor(() =>
        expect(axios.post).toHaveBeenCalledWith(
          annotationQueueEndpoints.getOrCreateDefault,
          { project_id: PROJECT },
        ),
      );
    },
  );
});
