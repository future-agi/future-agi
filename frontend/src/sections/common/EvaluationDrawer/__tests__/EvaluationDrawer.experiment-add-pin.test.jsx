// Adding an evaluation to an experiment posts to the experiment's add-eval,
// whose contract has no version pin and refuses unknown fields. The binding
// payload carries `pinned_version_id` for every host, so the experiment add
// must leave it out (code-eval params still reach the server); an edit of an
// existing experiment binding keeps it.
import React from "react";
import { createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import EvaluationDrawer from "../EvaluationDrawer";

const mocks = vi.hoisted(() => ({
  picker: null,
  list: { data: { evals: [] }, isLoading: false },
  datasetList: { data: undefined, isLoading: false },
  store: { pendingEditEvalId: null, clearPendingEditEval: () => {} },
}));

vi.mock("react-router", async (original) => ({
  ...(await original()),
  useParams: () => ({ experimentId: "exp-1" }),
}));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: {
    post: vi.fn(async () => ({
      data: { result: { message: "Evaluation added successfully" } },
    })),
  },
}));
vi.mock("src/sections/common/ux/toast", async (original) => ({
  ...(await original()),
  notify: vi.fn(),
}));
vi.mock("src/sections/common/EvalPicker", () => ({
  EvalPickerDrawer: (props) => {
    mocks.picker = props;
    return null;
  },
}));
vi.mock("../getEvalsList", () => ({
  useEvalsList: (_id, _payload, module) =>
    module === "dataset" ? mocks.datasetList : mocks.list,
  getUserEvalListKey: () => ["saved-evals"],
}));
vi.mock("../EvaluationsSelectionGrid", () => ({ default: () => null }));
vi.mock("../SavedEvalsList", () => ({ default: () => null }));
vi.mock("../SavedEvalsSkeleton", () => ({ default: () => null }));
vi.mock("../DeleteEval", () => ({ default: () => null }));
vi.mock("../RunEvals", () => ({ default: () => null }));
vi.mock("../CustomEvalsForm", () => ({ default: () => null }));
vi.mock("../EvaluationMappingForm", () => ({ default: () => null }));
vi.mock("../CreateEvaluationGroupDrawer", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("@iconify/react", async (original) => ({
  ...(await original()),
  Icon: () => null,
}));
vi.mock("src/sections/evals/store/useEvalStore", () => ({
  resetEvalStore: () => {},
}));
vi.mock("src/sections/develop-detail/states", () => ({
  useRunEvaluationStore: Object.assign((select) => select(mocks.store), {
    getState: () => mocks.store,
  }),
}));
vi.mock("src/hooks/use-drawer-stack", () => ({
  useDrawerCovered: () => false,
  coveredDrawerSx: () => ({}),
}));

beforeEach(() => {
  mocks.picker = null;
  vi.clearAllMocks();
});

function mountExperimentHost() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <EvaluationDrawer
        open
        id="dataset-1"
        module="experiment"
        onClose={() => {}}
        allColumns={[]}
        listComponent={<div />}
      />
    </QueryClientProvider>,
    { theme: createTheme({ customShadows: { drawer: "none" } }) },
  );
}

const selection = (extra = {}) => ({
  templateId: "template-1",
  name: "wc-range",
  model: "",
  mapping: { text: "column-1" },
  config: {},
  templateType: "code",
  params: { min_words: 1, max_words: 25 },
  versionId: null,
  ...extra,
});

describe("experiment host names in use", () => {
  it("gives the picker the experiment's and its dataset's eval names without disabling rows", async () => {
    mocks.list = { data: { evals: [{ name: "Tone" }] }, isLoading: false };
    mocks.datasetList = {
      data: { evals: [{ name: "pii-check" }] },
      isLoading: false,
    };
    try {
      mountExperimentHost();
      await waitFor(() =>
        expect(mocks.picker?.takenEvalNames).toEqual(["Tone", "pii-check"]),
      );
      expect(mocks.picker.existingEvals).toEqual([]);
    } finally {
      mocks.list = { data: { evals: [] }, isLoading: false };
      mocks.datasetList = { data: undefined, isLoading: false };
    }
  });
});

describe("experiment host version pin", () => {
  it.each([
    ["no version chosen", null],
    ["a chosen version", "version-1"],
  ])(
    "adds without pinned_version_id (%s) and keeps the params",
    async (_label, versionId) => {
      mountExperimentHost();
      await waitFor(() => expect(mocks.picker?.source).toBe("experiment"));
      let added;
      act(() => {
        added = mocks.picker.onEvalAdded(selection({ versionId }));
      });
      fireEvent.click(
        await screen.findByRole("button", { name: "Add and score" }),
      );
      await act(async () => {
        await added;
      });
      await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
      const [url, body] = axios.post.mock.calls[0];
      expect(url).toBe(endpoints.develop.experiment.addEval("exp-1"));
      expect(body).not.toHaveProperty("pinned_version_id");
      expect(body).toMatchObject({
        name: "wc-range",
        template_id: "template-1",
        run: true,
        config: { params: { min_words: 1, max_words: 25 } },
      });
    },
  );

  it("keeps the pin when an existing experiment binding is edited", async () => {
    mountExperimentHost();
    await waitFor(() => expect(mocks.picker?.source).toBe("experiment"));
    let edited;
    act(() => {
      edited = mocks.picker.onEvalAdded(
        selection({ userEvalId: "user-eval-1", versionId: "version-1" }),
      );
    });
    fireEvent.click(
      await screen.findByRole("button", { name: "Update and re-score" }),
    );
    await act(async () => {
      await edited;
    });
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    const [url, body] = axios.post.mock.calls[0];
    expect(url).toBe(
      endpoints.develop.eval.editEval("dataset-1", "user-eval-1"),
    );
    expect(body).toMatchObject({
      pinned_version_id: "version-1",
      experiment_id: "exp-1",
    });
  });
});
