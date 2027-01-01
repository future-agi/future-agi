import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import RemoteAuthFields from "../RemoteAuthFields";
import ScoreRunDialog from "../ScoreRunDialog";
import { formFromDetail } from "../remoteScorerForm";

// The answers below have the shape model_hub/views/remote_eval.py sends:
// detail_of, options (score_run_options), RemoteJobView and persist_child.

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  navigate: vi.fn(),
  notify: vi.fn(),
}));

vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: mocks.get, post: mocks.post },
}));
vi.mock("react-router", async (original) => ({
  ...(await original()),
  useNavigate: () => mocks.navigate,
}));
vi.mock("notistack", async (original) => ({
  ...(await original()),
  useSnackbar: () => ({ enqueueSnackbar: mocks.notify }),
}));

const DETAIL = {
  id: "scorer-1",
  name: "refund_check",
  description: "",
  eval_type: "remote",
  pass_threshold: 0.5,
  remote: {
    url: "https://scorer.example.com/score",
    auth: { kind: "hmac" },
    mapping: {},
    output: { type: "score", score_field: "score", reason_field: "reason" },
    timeout_ms: 15000,
    retries: 0,
    retry_on: [],
    calls_at_a_time: 1,
    send: "row",
  },
  version: "V1",
  host: "scorer.example.com",
  signing: { previous_valid_until: null },
};

const OPTIONS = [
  {
    dataset_id: "ds-1",
    dataset_name: "Support answers",
    runs: [
      {
        run_id: "run-1",
        label: "Run #1",
        experiment_name: "",
        rows: [{ id: "row-1", label: "Row 1" }],
      },
    ],
  },
];

const jobOf = (experimentId) => ({
  job_id: "job-1",
  status: "done",
  sent: 1,
  total: 1,
  failed: 0,
  error: "",
  result: {
    child_run_id: "run-2",
    child_label: "Run #2",
    from_label: "Run #1",
    dataset_id: "ds-1",
    experiment_id: experimentId,
    scored: 1,
    failed: 0,
    new_eval: true,
    unit: "row",
    moved_cells: 1,
    rows: [],
    error: null,
  },
});

const answer = (result) => Promise.resolve({ data: { result } });

const choose = async (label, option) => {
  fireEvent.mouseDown(screen.getByLabelText(label));
  fireEvent.click(await screen.findByRole("option", { name: option }));
};

beforeEach(() => vi.clearAllMocks());

describe("remote scorer parts on the server's answers", () => {
  it("does not promise a new secret for a scorer that already has one", () => {
    const { rerender } = render(
      <RemoteAuthFields
        form={formFromDetail(DETAIL)}
        set={() => () => {}}
        shown={{}}
        detail={DETAIL}
      />,
    );
    expect(screen.getByText(/the secret you copied/)).toBeInTheDocument();
    // The server makes a new secret for a changed address.
    rerender(
      <RemoteAuthFields
        form={{ ...formFromDetail(DETAIL), url: "https://new.example.com/s" }}
        set={() => () => {}}
        shown={{}}
        detail={DETAIL}
      />,
    );
    expect(screen.getByText(/makes the signing secret/)).toBeInTheDocument();
    const open = {
      ...DETAIL,
      remote: { ...DETAIL.remote, auth: { kind: "none" } },
    };
    rerender(
      <RemoteAuthFields
        form={formFromDetail(DETAIL)}
        set={() => () => {}}
        shown={{}}
        detail={open}
      />,
    );
    expect(screen.getByText(/makes the signing secret/)).toBeInTheDocument();
  });

  it.each([
    [null, "/dashboard/develop/ds-1?tab=experiments&run=run-2"],
    [
      "exp-1",
      "/dashboard/develop/experiment/exp-1/data?datasetId=ds-1&run=run-2",
    ],
  ])("opens the scored run of experiment %s", async (experimentId, url) => {
    mocks.get.mockImplementation((path, config) => {
      if (path.includes("/remote/jobs/")) return answer(jobOf(experimentId));
      if (config?.params?.for === "score-run-calls")
        return answer({ ...DETAIL, score_run_calls: { calls: 1, cells: 1 } });
      return answer({ ...DETAIL, score_run_options: OPTIONS });
    });
    mocks.post.mockReturnValue(answer({ job_id: "job-1", status: "queued" }));
    render(
      <ScoreRunDialog
        open
        templateId="scorer-1"
        name="refund_check"
        host="scorer.example.com"
        onClose={() => {}}
      />,
    );
    await waitFor(() => expect(mocks.get).toHaveBeenCalled());
    await choose("Dataset", "Support answers");
    await choose("Run", /Run #1/);
    const start = screen.getByTestId("score-run-start");
    await waitFor(() => expect(start).toBeEnabled());
    fireEvent.click(start);
    await waitFor(() => expect(mocks.notify).toHaveBeenCalled());

    expect(mocks.notify.mock.calls[0][0]).toContain("1 row scored");
    render(mocks.notify.mock.calls[0][1].action());
    fireEvent.click(screen.getByTestId("score-run-open"));
    expect(mocks.navigate).toHaveBeenCalledWith(url);
  });
});
