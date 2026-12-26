import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { palette } from "src/theme/palette";
import { enqueueSnackbar } from "notistack";
import { SYNTHETIC_REQUEST_CANCELED_MESSAGE } from "./CreateSyntheticData/common";
import CreateSyntheticDataView from "./CreateSyntheticDataView";
import { resetEditSyntheticStates } from "./EditSyntheticData/state";

const h = vi.hoisted(() => ({ put: vi.fn(), post: vi.fn() }));
const DATASET = "11111111-1111-4111-8111-111111111111";
const UPDATE = `/model-hub/develops/${DATASET}/update-synthetic-config/`;
const CREATE = "/model-hub/develops/create-synthetic-dataset/";
const APPEND = `/model-hub/develops/${DATASET}/add_synthetic_data/`;
const clients = [];

vi.mock("src/utils/axios", () => ({
  default: { put: (...args) => h.put(...args), post: (...args) => h.post(...args) },
  endpoints: {
    develop: {
      updateSyntheticDataset: (id) => `/model-hub/develops/${id}/update-synthetic-config/`,
      createSyntheticDataset: "/model-hub/develops/create-synthetic-dataset/",
      addSyntheticDataset: (id) => `/model-hub/develops/${id}/add_synthetic_data/`,
    },
  },
}));
vi.mock("src/utils/Mixpanel", () => ({ trackEvent: vi.fn(), Events: {}, PropertyName: {} }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/api/knowledge-base/files", () => ({ useKnowledgeBaseList: () => ({ data: [] }) }));
vi.mock("src/hooks/useBeforeUnload", () => ({ useBeforeUnload: vi.fn() }));
vi.mock("src/sections/develop-detail/states", () => ({
  useDatasetOriginStore: () => ({ setProcessingComplete: vi.fn() }),
}));

// Keep the real editor submission, form state, option modal and mutation transport.
/* eslint-disable react/prop-types */
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/develop-detail/Common/PageHeadings", () => ({ default: () => null }));
vi.mock("./CreateSyntheticData/FormTabs", () => ({ default: () => null }));
vi.mock("./CreateSyntheticData/SummarySection", () => ({ default: () => null }));
vi.mock("./CreateSyntheticData/AddColumnForm", () => ({ default: () => null }));
vi.mock("./CreateSyntheticData/AddDescriptionForm", () => ({ default: () => null }));
vi.mock("./CreateSyntheticData/HelpCreateSyntheticData", () => ({ default: () => null }));
vi.mock("./CreateSyntheticData/DetailForm", async () => {
  const { useFormContext } = await import("react-hook-form");
  return {
    default: function TestDetails() {
      const { register } = useFormContext();
      return (
        <>
          <input aria-label="Rows to generate" type="number" {...register("rowNumber", { valueAsNumber: true })} />
          <button type="submit">Finish configuration</button>
        </>
      );
    },
  };
});
/* eslint-enable react/prop-types */

function mount(numRows = 20) {
  const client = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
  clients.push(client);
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={createTheme({ palette: palette("light") })}>
        <MemoryRouter initialEntries={[`/dashboard/develop/${DATASET}`]}>
          <Routes>
            <Route path="/dashboard/develop/:dataset" element={
              <CreateSyntheticDataView editMode editData={{
                dataset: { name: "Saved synthetic data", description: "Support questions", objective: "Support", patterns: "Short" },
                num_rows: numRows,
                // Added by normalize_synthetic_dataset_config
                // (model_hub/views/datasets/create/synthetic.py).
                num_rows_semantics: "total",
                config_version: 1,
                columns: [{ name: "question", data_type: "text", description: "A question", property: {} }],
              }} />
            } />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

async function openOptions() {
  fireEvent.change(screen.getByRole("spinbutton", { name: "Rows to generate" }), { target: { value: "10" } });
  fireEvent.click(screen.getByRole("button", { name: "Finish configuration" }));
  await screen.findByRole("radio", { name: /Replace the current dataset/ });
}

const replace = () =>
  fireEvent.click(screen.getByRole("button", { name: "Delete and replace" }));

beforeEach(() => {
  vi.clearAllMocks();
  resetEditSyntheticStates();
  // Leave transport pending: this suite checks requests, not success navigation.
  h.put.mockImplementation(() => new Promise(() => {}));
  h.post.mockImplementation(() => new Promise(() => {}));
});

afterEach(() => {
  cleanup();
  clients.splice(0).forEach((client) => client.clear());
  resetEditSyntheticStates();
});

const ALLOWED_SYNTHETIC_CONFIG_FIELDS = new Set([
  "dataset",
  "num_rows",
  "columns",
  "kb_id",
  "regenerate",
]);

describe("Edit Synthetic Data choices", () => {
  const chooseAppend = () => {
    fireEvent.click(screen.getByRole("radio", { name: /Add it to existing dataset/ }));
    fireEvent.click(screen.getByRole("button", { name: "Add rows" }));
  };

  // The append route answers a bare sentence (AddSyntheticData). It is the only
  // one that may be asked: update-synthetic-config/ deletes what the form does
  // not cover.
  it("adds rows through the append route and never through an update", async () => {
    h.post.mockResolvedValue({
      data: { status: true, result: "Data Generation Started" },
    });
    mount(20);
    await openOptions();
    const choice = screen.getByRole("radio", { name: /Add it to existing dataset/ });
    expect(choice).not.toBeChecked();
    expect(choice).toHaveAccessibleName(/Generates 10 new rows/);
    expect(choice).toHaveAccessibleName(/Existing rows and columns stay as they are/);
    chooseAppend();

    await waitFor(() => expect(h.post).toHaveBeenCalledTimes(1));
    const [url, body] = h.post.mock.calls[0];
    expect(url).toBe(APPEND);
    expect(body).toEqual({
      dataset: {
        name: "Saved synthetic data",
        description: "Support questions",
        objective: "Support",
        patterns: "Short",
      },
      num_rows: 10,
      columns: [{ name: "question", data_type: "text", description: "A question", property: {} }],
    });
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Generating 10 new rows. They fill in below the existing rows.",
        { variant: "success" },
      ),
    );
    expect(h.put).not.toHaveBeenCalled();
  });

  it("shows why the server refused to add rows, and says nothing was started", async () => {
    // GeneralMethods.bad_request, as the axios interceptor rejects it.
    h.post.mockRejectedValue({
      statusCode: 400,
      status: false,
      result:
        "Rows can only be added in the dataset's own columns. Not in this dataset: topic.",
    });
    mount();
    await openOptions();
    chooseAppend();
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Rows can only be added in the dataset's own columns. Not in this dataset: topic.",
        { variant: "error" },
      ),
    );
    expect(enqueueSnackbar).not.toHaveBeenCalledWith(
      expect.anything(),
      expect.objectContaining({ variant: "success" }),
    );
    expect(h.put).not.toHaveBeenCalled();
  });

  it("says what a replacement deletes before it is sent", async () => {
    mount();
    await openOptions();
    const choice = screen.getByRole("radio", { name: /Replace the current dataset/ });
    expect(choice).toBeChecked();
    expect(choice).toHaveAccessibleName(/Deletes every row and column in this dataset/);
    expect(choice).toHaveAccessibleName(/evaluation, run prompt and hand-made columns/);
    expect(h.put).not.toHaveBeenCalled();
  });

  it.each([10, 20])("sends an explicit replacement when the saved count is %s", async (numRows) => {
    mount(numRows);
    await openOptions();
    replace();
    await waitFor(() => expect(h.put).toHaveBeenCalledTimes(1));
    const sentPayload = h.put.mock.calls[0][1];
    expect(h.put).toHaveBeenCalledWith(
      UPDATE,
      expect.objectContaining({
        regenerate: true,
        num_rows: 10,
        columns: [{ name: "question", data_type: "text", description: "A question", property: {} }],
      }),
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    expect(
      Object.keys(sentPayload).filter((key) => !ALLOWED_SYNTHETIC_CONFIG_FIELDS.has(key)),
    ).toEqual([]);
    expect(h.post).not.toHaveBeenCalled();
  });

  it("keeps create-as-new on POST without append or regeneration flags", async () => {
    mount();
    await openOptions();
    fireEvent.click(screen.getByRole("radio", { name: /Create as new dataset/ }));
    fireEvent.change(screen.getByRole("textbox", { name: /Dataset name/ }), { target: { value: "New dataset" } });
    fireEvent.click(screen.getByRole("button", { name: "Create Dataset" }));
    await waitFor(() => expect(h.post).toHaveBeenCalledTimes(1));
    expect(h.post).toHaveBeenCalledWith(
      CREATE,
      expect.objectContaining({
        dataset: expect.objectContaining({ name: "New dataset" }), num_rows: 10,
      }),
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    expect(h.post.mock.calls[0][1]).not.toHaveProperty("generation_mode");
    expect(h.post.mock.calls[0][1]).not.toHaveProperty("regenerate");
    expect(h.put).not.toHaveBeenCalled();
  });

  it("aborts the pending request and shows the honest info toast when Cancel request is clicked", async () => {
    let capturedSignal;
    h.put.mockImplementation(
      (_url, _payload, { signal }) =>
        new Promise((_resolve, reject) => {
          capturedSignal = signal;
          signal.addEventListener("abort", () => {
            reject(Object.assign(new Error("canceled"), { code: "ERR_CANCELED" }));
          });
        }),
    );

    mount();
    await openOptions();
    replace();
    await waitFor(() => expect(h.put).toHaveBeenCalledTimes(1));
    expect(capturedSignal.aborted).toBe(false);

    // The modal stays mounted while closing and renders the enabled Cancel request button while pending.
    const cancelBtn = await screen.findByRole("button", { name: "Cancel request" });
    fireEvent.click(cancelBtn);

    expect(capturedSignal.aborted).toBe(true);
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        SYNTHETIC_REQUEST_CANCELED_MESSAGE,
        { variant: "info" },
      ),
    );
    expect(enqueueSnackbar).not.toHaveBeenCalledWith(
      expect.anything(),
      expect.objectContaining({ variant: "error" }),
    );
  });

  it("shows the info toast when the axios interceptor rejects with transportCode ERR_CANCELED", async () => {
    let capturedSignal;
    h.put.mockImplementation(
      (_url, _payload, { signal }) =>
        new Promise((_resolve, reject) => {
          capturedSignal = signal;
          signal.addEventListener("abort", () => {
            reject({ message: "canceled", transportCode: "ERR_CANCELED" });
          });
        }),
    );

    mount();
    await openOptions();
    replace();
    await waitFor(() => expect(h.put).toHaveBeenCalledTimes(1));

    const cancelBtn = await screen.findByRole("button", { name: "Cancel request" });
    fireEvent.click(cancelBtn);

    expect(capturedSignal.aborted).toBe(true);
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        SYNTHETIC_REQUEST_CANCELED_MESSAGE,
        { variant: "info" },
      ),
    );
    expect(enqueueSnackbar).not.toHaveBeenCalledWith(
      expect.anything(),
      expect.objectContaining({ variant: "error" }),
    );
  });

  it("aborts silently on unmount without showing a toast", async () => {
    let capturedSignal;
    h.put.mockImplementation(
      (_url, _payload, { signal }) =>
        new Promise((_resolve, reject) => {
          capturedSignal = signal;
          signal.addEventListener("abort", () => {
            reject(Object.assign(new Error("canceled"), { code: "ERR_CANCELED" }));
          });
        }),
    );

    const { unmount } = mount();
    await openOptions();
    replace();
    await waitFor(() => expect(h.put).toHaveBeenCalledTimes(1));

    unmount();
    expect(capturedSignal.aborted).toBe(true);
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });
});
