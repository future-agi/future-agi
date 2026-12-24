import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "src/utils/test-utils";
import ImproveJudgePanel from "../ImproveJudgePanel";

// Runs build the judge from the stored rule_prompt, and the version endpoint
// (separate_evals.EvalTemplateVersionCreateView) copies the stored definition,
// not the snapshot it is sent. So a save stores the draft before it asks for
// the version.
const mocks = vi.hoisted(() => ({
  improve: vi.fn(),
  notify: vi.fn(),
  invalidate: vi.fn(),
  calls: [],
  versions: [],
  versionError: null,
}));
const TEMPLATE = "10000000-0000-4000-8000-000000000001";
const SOURCE_KEY =
  "20000000-0000-4000-8000-000000000001:30000000-0000-4000-8000-000000000001";
const ROWS = [
  "40000000-0000-4000-8000-000000000001",
  "40000000-0000-4000-8000-000000000002",
];
const DRAFT = "Judge {{output}}\nRequire an answer.";

vi.mock("../alignmentApi", () => ({
  editableCopyOf: vi.fn(),
  useCustomPrices: () => ({ customPrices: null, refresh: vi.fn() }),
  useImprove: () => ({ mutateAsync: mocks.improve, isPending: false }),
  useRefreshAgreement: () => vi.fn(),
}));
vi.mock("src/sections/evals/hooks/useEvalVersions", () => ({
  useEvalVersions: () => ({
    data: {
      template_id: TEMPLATE,
      versions: mocks.versions,
      total: mocks.versions.length,
    },
  }),
}));
vi.mock("notistack", () => ({
  useSnackbar: () => ({ enqueueSnackbar: mocks.notify }),
}));
vi.mock("@tanstack/react-query", async (importOriginal) => ({
  ...(await importOriginal()),
  useQueryClient: () => ({ invalidateQueries: mocks.invalidate }),
}));
vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(),
    // EvalTemplateUpdateResponseSerializer.
    put: async (url, body) => {
      mocks.calls.push({ method: "put", url, body });
      return {
        data: {
          status: true,
          result: { id: TEMPLATE, name: "Correctness", updated: true },
        },
      };
    },
    // EvalTemplateVersionResponseSerializer.
    post: async (url, body) => {
      mocks.calls.push({ method: "post", url, body });
      if (mocks.versionError) throw mocks.versionError;
      const number = mocks.versions[0].version_number + 1;
      return {
        data: {
          status: true,
          result: {
            id: `50000000-0000-4000-8000-00000000000${number}`,
            version_number: number,
            is_default: true,
            test_mapping: null,
          },
        },
      };
    },
  },
  endpoints: {
    develop: {
      eval: {
        createEvalVersion: (id) => `/${id}/versions/create/`,
        updateEvalTemplate: (id) => `/${id}/update/`,
      },
    },
  },
}));

// EvalVersionItem (model_hub/types.py); the list comes newest first.
const versionItem = (number, isDefault) => ({
  jev_mapping: null,
  id: `50000000-0000-4000-8000-00000000000${number}`,
  version_number: number,
  is_default: isDefault,
  criteria: `Judge {{output}}, v${number}`,
  model: "turing_large",
  config_snapshot: { rule_prompt: `Judge {{output}}, v${number}` },
  created_by_name: "Test User",
  created_by_email: "",
  created_at: "2026-12-01T00:00:00+00:00",
  prompt_messages: [],
  output_type_normalized: "pass_fail",
  pass_threshold: 0.5,
  choice_scores: null,
  error_localizer_enabled: false,
  multi_choice: false,
  choices: null,
  eval_tags: [],
  choices_map: {},
  test_mapping: null,
});
// v2 was saved, then v1 was made the default again.
const ROLLED_BACK = [versionItem(2, false), versionItem(1, true)];

// EvalImproveResult (model_hub/serializers/eval_improve.py).
const base = {
  current: { from_saved: true, version: 1, judge_model: "turing_large" },
  split: {
    draft_rows: [ROWS[0]],
    check_rows: [ROWS[1]],
    seed: "seed-1",
    draft_share: 50,
  },
  draft_notes: 0,
  before: { draft: 0, check: 0, all: 0, stored: 0 },
};
const plan = {
  ...base,
  candidates: [
    {
      kind: "add",
      clause: "Require an answer.",
      source: "labels",
      from: { row_ids: [ROWS[0]], row_labels: [ROWS[0]] },
      instructions: DRAFT,
      agreement: { draft: 1, check: 1, all: 1 },
      disagreements: [],
    },
  ],
};
const verdicts = ROWS.map((row, i) => ({
  row_id: row,
  row_label: row,
  part: i === 0 ? "draft" : "check",
  human: "Passed",
  stored: "Failed",
  before: "Failed",
  after: "Passed",
}));
const scored = {
  ...base,
  draft: { instructions: DRAFT },
  after: { draft: 1, check: 1, all: 1 },
  verdicts,
  flips: verdicts.map((v) => ({ ...v, toward_reviewer: true })),
  disagreements: [],
};

// The server drafts and scores from this version.
const improveFrom = (version) => {
  const current = { ...base.current, version };
  mocks.improve
    .mockReset()
    .mockResolvedValueOnce({ ...plan, current })
    .mockResolvedValueOnce({ ...scored, current });
};

const click = (testId) =>
  act(async () => {
    fireEvent.click(screen.getByTestId(testId));
  });

const scoreADraft = async () => {
  render(
    <ImproveJudgePanel
      templateId={TEMPLATE}
      templateName="Correctness"
      mode="improve"
      report={{
        n: 2,
        judge_model: "turing_large",
        source_key: SOURCE_KEY,
      }}
    />,
  );
  fireEvent.change(screen.getByLabelText("Draft share %"), {
    target: { value: "50" },
  });
  fireEvent.change(screen.getByLabelText("Seed"), {
    target: { value: "seed-1" },
  });
  await click("w7-draft");
  await click("w7-draft-go");
  fireEvent.click(screen.getByLabelText("Require an answer."));
  await click("w7-score-draft");
  await click("w7-improve-go");
};

describe("ImproveJudgePanel save", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.calls.length = 0;
    mocks.versions = [versionItem(1, true)];
    mocks.versionError = null;
    improveFrom(1);
  });

  it("stores the draft as the judge's instructions, then makes the one version from it", async () => {
    await scoreADraft();
    expect(screen.getByTestId("w7-save-version")).toHaveTextContent(
      "Save as v2",
    );
    await click("w7-save-version");

    expect(mocks.calls.map(({ method, url }) => [method, url])).toEqual([
      ["put", `/${TEMPLATE}/update/`],
      ["post", `/${TEMPLATE}/versions/create/`],
    ]);
    // is_draft: an update that is not a draft would save a version itself.
    expect(mocks.calls[0].body).toEqual({
      instructions: DRAFT,
      is_draft: true,
    });
    expect(mocks.calls[1].body).toMatchObject({
      criteria: DRAFT,
      model: "turing_large",
    });
    expect(screen.getByTestId("w7-save-version")).toHaveTextContent("Saved v2");
    expect(mocks.notify).toHaveBeenCalledTimes(1);
    expect(mocks.notify.mock.calls[0][1]).toEqual({ variant: "success" });
    // The Details tab must not keep, and save back, the old instructions.
    expect(mocks.invalidate).toHaveBeenCalledWith({
      queryKey: ["evals", "detail", TEMPLATE],
    });
  });

  it("says so when the version is refused, and lets the user try again", async () => {
    // api_errors.build_error_envelope, as src/utils/axios rejects with it.
    const message = "Evaluation template version could not be created";
    mocks.versionError = {
      status: false,
      type: "validation_error",
      code: "invalid",
      detail: message,
      message,
      error: message,
      result: message,
      statusCode: 400,
    };
    await scoreADraft();
    await click("w7-save-version");

    expect(mocks.notify).toHaveBeenCalledTimes(1);
    expect(mocks.notify).toHaveBeenCalledWith(message, { variant: "error" });
    expect(screen.getByTestId("w7-save-version")).toHaveTextContent(
      "Save as v2",
    );
    expect(screen.getByTestId("w7-save-version")).toBeEnabled();
  });

  it("saves a draft of the default version when a newer one was rolled back", async () => {
    mocks.versions = ROLLED_BACK;
    await scoreADraft();
    expect(screen.queryByTestId("w7-improve-moved")).toBeNull();
    expect(screen.getByTestId("w7-save-version")).toHaveTextContent(
      "Save as v3",
    );
    await click("w7-save-version");

    expect(mocks.calls).toHaveLength(2);
    const { aligned_on } = mocks.calls[1].body.config_snapshot;
    expect(aligned_on.from_version).toBe(1);
    // v2 may hold the same numbers: this save's record is still its own.
    expect(Date.parse(aligned_on.saved_at)).not.toBeNaN();
    expect(screen.getByTestId("w7-save-version")).toHaveTextContent("Saved v3");
  });

  it("does not save a draft of a version that is no longer the default", async () => {
    mocks.versions = ROLLED_BACK;
    improveFrom(2);
    await scoreADraft();

    expect(screen.getByTestId("w7-improve-moved")).toHaveTextContent(
      "v1 became the current version after this draft was scored. Score the draft again to build on v1.",
    );
    expect(screen.getByTestId("w7-save-version")).toBeDisabled();
  });

  it("takes the newest version as the current one when none is flagged", async () => {
    mocks.versions = [versionItem(2, false), versionItem(1, false)];
    improveFrom(2);
    await scoreADraft();

    expect(screen.queryByTestId("w7-improve-moved")).toBeNull();
    expect(screen.getByTestId("w7-save-version")).toHaveTextContent(
      "Save as v3",
    );
    expect(screen.getByTestId("w7-save-version")).toBeEnabled();
  });
});
