import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { endpoints } from "src/utils/axios";
import {
  getContractedApiMethods,
  isApiContractExceptionPath,
  isContractedApiPath,
} from "src/api/contracts/api-surface";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { madeRealPathTemplates } from "src/launch/madeReal";
import { analysisRouteOffered } from "src/sections/common/Collab/routeOffer";
import ClassificationView from "../ClassificationView";
import ClassificationSetupDialog from "../ClassificationSetupDialog";
import { CLASSIFICATION_KEY } from "../classificationModel";

const h = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: h.get, put: h.put },
  };
});

const TEMPLATE = "/model-hub/datasets/{dataset_id}/classification/";
const DATASET = "00000000-0000-0000-0000-000000000001";
const COLUMN = "00000000-0000-0000-0000-000000000002";
const RUN = "00000000-0000-0000-0000-000000000003";
const PATH = `/model-hub/datasets/${DATASET}/classification/`;
const COLUMNS = [{ id: COLUMN, name: "Expected label", data_type: "text" }];
const SETUP = {
  truth_column: COLUMN,
  predicted: "output.intent",
  positive: "yes",
  label_map: { yep: "yes" },
};
const answer = (result) => ({ data: { status: true, result } });
const previewKey = (predicted) => [
  CLASSIFICATION_KEY,
  DATASET,
  "draft",
  RUN,
  COLUMN,
  predicted,
];
let client;
const mount = (ui) =>
  render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);

beforeEach(() => {
  h.get.mockReset();
  h.put.mockReset();
  client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
      mutations: { retry: false },
    },
  });
  // Hidden surfaces still need their component behavior exercised.
  setLaunchOverrideForTest({ launch: false });
});
afterEach(() => {
  cleanup();
  client.clear();
  setLaunchOverrideForTest(null);
});

it("publishes both methods and keeps the shared builder callable", () => {
  setLaunchOverrideForTest({ launch: true, showUnreleased: false });
  expect(isContractedApiPath(TEMPLATE)).toBe(true);
  expect(getContractedApiMethods(TEMPLATE)).toEqual(["get", "put"]);
  expect(isApiContractExceptionPath(TEMPLATE)).toBe(false);
  expect(endpoints.develop.w5.classification(DATASET)).toBe(PATH);
  expect(analysisRouteOffered("classification")).toBe(
    madeRealPathTemplates().has(TEMPLATE),
  );
});

it("reads and opens setup when no runs are selected", async () => {
  h.get.mockResolvedValue(answer({ setup: null, columns: COLUMNS }));
  mount(
    <ClassificationView datasetId={DATASET} runs={[]} onOpenRows={vi.fn()} />,
  );
  await waitFor(() =>
    expect(h.get).toHaveBeenCalledWith(PATH, { params: { runs: "" } }),
  );
  const open = screen.getByRole("button", {
    name: "Set up classification",
  });
  await waitFor(() => expect(open).toBeEnabled());
  fireEvent.click(open);
  expect(screen.getByRole("dialog")).toHaveTextContent("Classification setup");
  expect(screen.getByRole("button", { name: "Save setup" })).toBeDisabled();
});

it("preserves a saved label map and positive class without a preview", async () => {
  const onClose = vi.fn();
  h.put.mockResolvedValue(answer({ setup: SETUP }));
  mount(
    <ClassificationSetupDialog
      open
      onClose={onClose}
      datasetId={DATASET}
      runIds={[]}
      columns={COLUMNS}
      setup={SETUP}
    />,
  );
  expect(
    screen.getByRole("combobox", { name: "Positive class" }),
  ).toHaveTextContent("yes");
  fireEvent.click(screen.getByRole("button", { name: "Save setup" }));
  await waitFor(() => expect(h.put).toHaveBeenCalledWith(PATH, SETUP));
  await waitFor(() => expect(onClose).toHaveBeenCalledWith(true));
  expect(h.get).not.toHaveBeenCalled();
});

it.each(["predicted", "positive"])(
  "preserves dataset mappings after a subset preview when editing %s",
  async (field) => {
    let persisted = SETUP;
    h.get.mockImplementation((_path, { params }) =>
      Promise.resolve(
        answer({
          setup: persisted,
          columns: COLUMNS,
          ...(params.truth_column
            ? {
                truth_labels: ["no"],
                predicted_labels: ["no"],
                runs: { [RUN]: { n: 1 } },
              }
            : {}),
        }),
      ),
    );
    h.put.mockImplementation((_path, body) => {
      persisted = { ...body, label_map: { ...body.label_map } };
      return Promise.resolve(answer({ setup: persisted }));
    });
    mount(
      <ClassificationView
        datasetId={DATASET}
        runs={[{ run_id: RUN, label: "#1" }]}
        onOpenRows={vi.fn()}
      />,
    );
    fireEvent.click(await screen.findByRole("button", { name: "Edit setup" }));
    await screen.findByTestId("classification-labels");
    const replacement = {
      ...SETUP,
      ...(field === "predicted"
        ? { predicted: "output.label" }
        : { positive: null }),
    };
    if (field === "predicted") {
      fireEvent.change(screen.getByRole("textbox", { name: "Predicted" }), {
        target: { value: replacement.predicted },
      });
      await waitFor(() =>
        expect(client.getQueryState(previewKey("output.label"))?.status).toBe(
          "success",
        ),
      );
    } else {
      fireEvent.mouseDown(
        screen.getByRole("combobox", { name: "Positive class" }),
      );
      fireEvent.click(
        await screen.findByRole("option", {
          name: "None (every class counts the same)",
        }),
      );
    }
    fireEvent.click(screen.getByRole("button", { name: "Save setup" }));
    await waitFor(() => expect(h.put).toHaveBeenCalledWith(PATH, replacement));
    expect(persisted).toEqual(replacement);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() =>
      expect(screen.getByTestId("classification-setup")).toHaveTextContent(
        "1 predicted labels mapped",
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "Edit setup" }));
    await screen.findByTestId("classification-labels");
    expect(screen.getByRole("combobox", { name: "Map yep" })).toHaveTextContent(
      "yes",
    );
    expect(screen.getByRole("textbox", { name: "Predicted" })).toHaveValue(
      replacement.predicted,
    );
    expect(
      screen.getByRole("combobox", { name: "Positive class" }),
    ).toHaveTextContent(
      replacement.positive ?? "None (every class counts the same)",
    );
  },
);

it("retains a draft mapping when the next preview omits its source label", async () => {
  const onClose = vi.fn();
  const setup = { ...SETUP, label_map: {} };
  h.get.mockImplementation((_path, { params }) =>
    Promise.resolve(
      answer({
        truth_labels: ["no", "yes"],
        predicted_labels:
          params.predicted === "output.intent" ? ["yep"] : ["no"],
        runs: { [RUN]: { n: params.predicted === "output.intent" ? 1 : 2 } },
      }),
    ),
  );
  const replacement = { ...SETUP, predicted: "output.label" };
  h.put.mockResolvedValue(answer({ setup: replacement }));
  mount(
    <ClassificationSetupDialog
      open
      onClose={onClose}
      datasetId={DATASET}
      runIds={[RUN]}
      columns={COLUMNS}
      setup={setup}
    />,
  );
  fireEvent.mouseDown(await screen.findByRole("combobox", { name: "Map yep" }));
  fireEvent.click(await screen.findByRole("option", { name: "yes" }));
  fireEvent.change(screen.getByRole("textbox", { name: "Predicted" }), {
    target: { value: "output.label" },
  });
  await waitFor(() =>
    expect(client.getQueryState(previewKey("output.label"))?.status).toBe(
      "success",
    ),
  );
  await waitFor(() =>
    expect(screen.getByTestId("classification-labels")).toHaveTextContent(
      "2 predictions read on the runs in view",
    ),
  );
  fireEvent.click(screen.getByRole("button", { name: "Save setup" }));
  await waitFor(() => expect(h.put).toHaveBeenCalledWith(PATH, replacement));
  await waitFor(() => expect(onClose).toHaveBeenCalledWith(true));
});

it("removes a saved mapping only after an explicit edit", async () => {
  const replacement = { ...SETUP, label_map: {} };
  h.get.mockResolvedValue(
    answer({ truth_labels: ["no"], predicted_labels: ["no"], runs: {} }),
  );
  h.put.mockResolvedValue(answer({ setup: replacement }));
  mount(
    <ClassificationSetupDialog
      open
      onClose={vi.fn()}
      datasetId={DATASET}
      runIds={[RUN]}
      columns={COLUMNS}
      setup={SETUP}
    />,
  );
  await screen.findByTestId("classification-labels");
  fireEvent.mouseDown(screen.getByRole("combobox", { name: "Map yep" }));
  fireEvent.click(
    await screen.findByRole("option", { name: "itself (no match)" }),
  );
  fireEvent.click(screen.getByRole("button", { name: "Save setup" }));
  await waitFor(() => expect(h.put).toHaveBeenCalledWith(PATH, replacement));
});

it.each([
  [409, "normalized"],
  [503, "normalized"],
  [409, "axios"],
  [503, "axios"],
])(
  "surfaces evidence errors while keeping saved setup repairable (%s, %s)",
  async (status, shape) => {
    const message =
      status === 409
        ? "Immutable run evidence is incomplete or incompatible with classification."
        : "Classification evidence is temporarily unavailable. Retry later.";
    const failure =
      shape === "normalized"
        ? { statusCode: status, status: false, result: message }
        : { response: { status, data: { status: false, result: message } } };
    let persisted = SETUP;
    h.get.mockImplementation((_path, { params }) =>
      params.runs
        ? Promise.reject(failure)
        : Promise.resolve(answer({ setup: persisted, columns: COLUMNS })),
    );
    h.put.mockImplementation((_path, body) => {
      persisted = { ...body, label_map: { ...body.label_map } };
      return Promise.resolve(answer({ setup: persisted }));
    });
    mount(
      <ClassificationView
        datasetId={DATASET}
        runs={[{ run_id: RUN, label: "#1" }]}
        onOpenRows={vi.fn()}
      />,
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    const edit = await screen.findByRole("button", { name: "Edit setup" });
    expect(edit).toBeEnabled();
    expect(h.get).toHaveBeenCalledWith(PATH, { params: { runs: RUN } });
    expect(h.get).toHaveBeenCalledWith(PATH, { params: { runs: "" } });
    expect(screen.queryByTestId("classification-runs")).toBeNull();
    const metricReads = () =>
      h.get.mock.calls.filter(
        ([, { params }]) => params.runs === RUN && !params.truth_column,
      ).length;
    const reads = metricReads();
    fireEvent.click(
      screen.getByRole("button", { name: "Retry classification" }),
    );
    await waitFor(() => expect(metricReads()).toBe(reads + 1));
    fireEvent.click(screen.getByRole("button", { name: "Edit setup" }));
    const dialog = screen.getByRole("dialog");
    expect(dialog).toHaveTextContent("Classification setup");
    await within(dialog).findByText(message, { exact: false });
    await waitFor(() =>
      expect(client.getQueryState(previewKey(SETUP.predicted))?.status).toBe(
        "error",
      ),
    );
    fireEvent.change(screen.getByRole("textbox", { name: "Predicted" }), {
      target: { value: "output.label" },
    });
    await waitFor(() =>
      expect(client.getQueryState(previewKey("output.label"))?.status).toBe(
        "error",
      ),
    );
    expect(h.get).toHaveBeenCalledWith(PATH, {
      params: { runs: RUN, truth_column: COLUMN, predicted: "output.label" },
    });
    expect(
      await within(dialog).findByText(message, { exact: false }),
    ).toBeVisible();
    const save = screen.getByRole("button", { name: "Save setup" });
    expect(save).toBeEnabled();
    fireEvent.click(save);
    const replacement = { ...SETUP, predicted: "output.label" };
    await waitFor(() => expect(h.put).toHaveBeenCalledWith(PATH, replacement));
    expect(persisted).toEqual(replacement);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    await waitFor(() =>
      expect(screen.getByTestId("classification-setup")).toHaveTextContent(
        "Predicted: output.label",
      ),
    );
    expect(screen.queryByTestId("classification-runs")).toBeNull();
  },
);

it.each([
  "",
  " ",
  "intent",
  "output[0]",
  "output..label",
  `output.${"x".repeat(506)}`,
])(
  "rejects an invalid predicted path after an unavailable preview (%j)",
  async (predicted) => {
    h.get.mockRejectedValue({ statusCode: 503 });
    mount(
      <ClassificationSetupDialog
        open
        onClose={vi.fn()}
        datasetId={DATASET}
        runIds={[RUN]}
        columns={COLUMNS}
        setup={SETUP}
      />,
    );
    await waitFor(() =>
      expect(client.getQueryState(previewKey(SETUP.predicted))?.status).toBe(
        "error",
      ),
    );
    fireEvent.change(screen.getByRole("textbox", { name: "Predicted" }), {
      target: { value: predicted },
    });
    const save = screen.getByRole("button", { name: "Save setup" });
    expect(save).toBeDisabled();
    fireEvent.click(save);
    expect(h.put).not.toHaveBeenCalled();
  },
);

it("requires a live truth column even without a preview", () => {
  mount(
    <ClassificationSetupDialog
      open
      onClose={vi.fn()}
      datasetId={DATASET}
      runIds={[]}
      columns={[]}
      setup={SETUP}
    />,
  );
  const save = screen.getByRole("button", { name: "Save setup" });
  expect(save).toBeDisabled();
  fireEvent.click(save);
  expect(h.put).not.toHaveBeenCalled();
});

it.each([400, 403, 404])(
  "does not treat a refused preview as unavailable evidence (%s)",
  async (status) => {
    h.get.mockRejectedValue({ statusCode: status });
    mount(
      <ClassificationSetupDialog
        open
        onClose={vi.fn()}
        datasetId={DATASET}
        runIds={[RUN]}
        columns={COLUMNS}
        setup={SETUP}
      />,
    );
    await waitFor(() =>
      expect(client.getQueryState(previewKey(SETUP.predicted))?.status).toBe(
        "error",
      ),
    );
    const save = screen.getByRole("button", { name: "Save setup" });
    expect(save).toBeDisabled();
    fireEvent.click(save);
    expect(h.put).not.toHaveBeenCalled();
  },
);
