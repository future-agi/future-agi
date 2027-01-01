/* eslint-disable react/prop-types */
// The real imports route has no `source.kind: "file"` (it answers 400), so on
// the real backend "Upload a file" posts the file itself to
// add_rows_from_file/ even though versions and imports are both released.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { palette } from "src/theme/palette";
import { endpoints } from "src/utils/axios";
import { datasetVersionsKey } from "src/api/develop/dataset-versions";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import {
  gridWritesClassic,
  setRealBackendForTests,
} from "src/sections/develop/realBackendCaps";
import UploadFileModal from "../UploadFileModal";

const h = vi.hoisted(() => ({
  post: vi.fn(),
  get: vi.fn(),
  snackbar: vi.fn(),
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: {
    post: (...args) => h.post(...args),
    get: (...args) => h.get(...args),
  },
}));
vi.mock("src/components/snackbar", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => h.snackbar(...args),
}));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const DATASET = "11111111-1111-4111-8111-111111111111";
const OTHER = "22222222-2222-4222-8222-222222222222";
const IMPORTS = "/model-hub/datasets/imports/";
const CSV = "question,answer\nWhere is it?,Friday\n";

let client;
let props;

beforeEach(() => {
  vi.clearAllMocks();
  h.get.mockResolvedValue({ data: { result: {} } });
  h.post.mockResolvedValue({
    data: { status: true, result: "1 Row(s) added successfully" },
  });
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  props = { onClose: vi.fn(), refreshGrid: vi.fn(), closeDrawer: vi.fn() };
});
afterEach(() => {
  cleanup();
  client.clear();
  setRealBackendForTests(null);
  setLaunchOverrideForTest(null);
});

const renderModal = () =>
  render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={createTheme({ palette: palette("light") })}>
        <UploadFileModal open datasetId={DATASET} {...props} />
      </ThemeProvider>
    </QueryClientProvider>,
  );

const chooseFile = () => {
  const file = new File([CSV], "rows.csv", { type: "text/csv" });
  // jsdom's File has no text(); browsers do.
  if (typeof file.text !== "function") file.text = async () => CSV;
  fireEvent.change(document.querySelector('input[type="file"]'), {
    target: { files: [file] },
  });
  return file;
};

const importPosts = () =>
  h.post.mock.calls.filter(([url]) => String(url).includes(IMPORTS));

describe("Add rows > Upload a file on the real backend", () => {
  beforeEach(() => {
    setRealBackendForTests(true);
    setLaunchOverrideForTest({ launch: true });
  });

  it("posts the file as multipart to add_rows_from_file, never to imports", async () => {
    // The state that broke: versioned writes are on.
    expect(gridWritesClassic()).toBe(false);
    renderModal();
    const file = chooseFile();
    const add = await screen.findByRole("button", { name: "Add rows" });
    await waitFor(() => expect(add).toBeEnabled());
    fireEvent.click(add);

    await waitFor(() => expect(props.closeDrawer).toHaveBeenCalledOnce());
    expect(h.post).toHaveBeenCalledOnce();
    const [url, body, config] = h.post.mock.calls[0];
    expect(url).toBe(endpoints.develop.uploadDatasetRow);
    expect(url).toBe("/model-hub/develops/add_rows_from_file/");
    expect(body).toBeInstanceOf(FormData);
    expect([...body.keys()].sort()).toEqual(["dataset_id", "file"]);
    expect(body.get("dataset_id")).toBe(DATASET);
    expect(body.get("file").name).toBe(file.name);
    expect(config.headers["Content-Type"]).toBe("multipart/form-data");
    expect(importPosts()).toEqual([]);
    expect(h.snackbar).toHaveBeenCalledWith("Rows added to this dataset.", {
      variant: "success",
    });
  });

  it("refreshes the grid and every cached read of this dataset only", async () => {
    const stale = [
      ["dataset-detail", DATASET, 0],
      ["dataset-detail-average", DATASET],
      ["json-column-schema", DATASET],
      ["get-dataset-columns", DATASET, {}],
      ["develop", "row-view", DATASET, "row", "r1"],
      datasetVersionsKey(DATASET),
    ];
    const other = ["dataset-detail", OTHER, 0];
    [...stale, other].forEach((key) => client.setQueryData(key, {}));
    renderModal();
    chooseFile();
    const add = await screen.findByRole("button", { name: "Add rows" });
    await waitFor(() => expect(add).toBeEnabled());
    fireEvent.click(add);

    await waitFor(() => expect(props.refreshGrid).toHaveBeenCalledOnce());
    stale.forEach((key) =>
      expect(client.getQueryState(key).isInvalidated, key.join("/")).toBe(true),
    );
    expect(client.getQueryState(other).isInvalidated).toBe(false);
    expect(props.onClose).toHaveBeenCalledOnce();
  });

  it("keeps the dialog open and refreshes nothing when the upload fails", async () => {
    h.post.mockRejectedValue({ result: "The file is empty" });
    renderModal();
    chooseFile();
    const add = await screen.findByRole("button", { name: "Add rows" });
    await waitFor(() => expect(add).toBeEnabled());
    fireEvent.click(add);

    await waitFor(() =>
      expect(h.snackbar).toHaveBeenCalledWith("The file is empty", {
        variant: "error",
      }),
    );
    expect(props.refreshGrid).not.toHaveBeenCalled();
    expect(props.onClose).not.toHaveBeenCalled();
  });
});

describe("Add rows > Upload a file in the prototype", () => {
  it("still previews the file through the imports route", async () => {
    setRealBackendForTests(false);
    renderModal();
    chooseFile();

    await waitFor(() => expect(importPosts()).toHaveLength(1));
    expect(importPosts()[0][1]).toMatchObject({
      op: "preview",
      source: { kind: "file", file_name: "rows.csv" },
    });
  });
});
