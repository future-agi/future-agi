/* eslint-disable react/prop-types */
// Add rows > Upload a file on a hosted build: dataset versions and import
// sources are claimed and shown, but grid writes go straight to the server.
// The file goes to add_rows_from_file/ (AddRowsFromFile in
// model_hub/views/develop_dataset.py), never to datasets/imports/, whose
// SourceSerializer takes no file source.
import React from "react";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import process from "node:process";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { gridWritesClassic } from "src/sections/develop/realBackendCaps";
import { useChangeSetStore } from "src/sections/develop-detail/DataTab/Versions/changeSetStore";
import UploadFileModal from "../UploadFileModal";

const h = vi.hoisted(() => ({
  post: vi.fn(),
  get: vi.fn(),
  snackbar: vi.fn(),
  close: vi.fn(),
  refresh: vi.fn(),
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: {
    post: (...args) => h.post(...args),
    get: (...args) => h.get(...args),
  },
}));
vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: (...args) => h.snackbar(...args),
}));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../UploadFileIllustration", () => ({ default: () => null }));
vi.mock("../../AddDatasetDrawer/UploadCard", () => ({
  default: () => <div>selected file</div>,
}));
vi.mock("src/components/hook-form", () => ({
  RHFUpload: ({ onDrop }) => (
    <button onClick={() => onDrop([new File(["a\n1\n"], "rows.csv")])}>
      Choose fixture
    </button>
  ),
}));

const DATASET = "11111111-1111-4111-8111-111111111111";
const CONTRACTS = readFileSync(
  resolve(process.cwd(), "../futureagi/model_hub/serializers/contracts.py"),
  "utf8",
);
const SERVER_FIELDS = [
  ...CONTRACTS.match(
    /class AddRowsFromFileRequestSerializer\(serializers\.Serializer\):\n((?: {4}.*\n)+)/,
  )[1].matchAll(/^ {4}(\w+) = /gm),
].map((m) => m[1]);

let client;
beforeEach(() => {
  vi.clearAllMocks();
  useChangeSetStore.setState({ sets: {} });
  vi.stubEnv("MODE", "production");
  setLaunchOverrideForTest({ launch: true });
  h.get.mockImplementation(() => new Promise(() => {}));
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
});
afterEach(() => {
  cleanup();
  client.clear();
  setLaunchOverrideForTest(null);
  vi.unstubAllEnvs();
});

async function addFile() {
  render(
    <QueryClientProvider client={client}>
      <UploadFileModal
        open
        onClose={h.close}
        refreshGrid={h.refresh}
        datasetId={DATASET}
      />
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByText("Choose fixture"));
  await screen.findByText("selected file");
  fireEvent.click(screen.getByRole("button", { name: "Add rows" }));
  await waitFor(() => expect(h.post).toHaveBeenCalledOnce());
}

describe("Add rows > Upload a file on a hosted build", () => {
  it("sends the file itself to the row upload route", async () => {
    // The dataset capability alone would open the staged window.
    expect(gridWritesClassic()).toBe(false);
    h.post.mockResolvedValue({
      data: { status: true, result: "1 Row(s) added successfully" },
    });

    await addFile();

    const [url, body] = h.post.mock.calls[0];
    expect(url).toBe("/model-hub/develops/add_rows_from_file/");
    expect([...body.keys()].sort()).toEqual(["dataset_id", "file"]);
    expect(SERVER_FIELDS).toEqual(expect.arrayContaining([...body.keys()]));
    expect(body.get("dataset_id")).toBe(DATASET);
    expect(body.get("file").name).toBe("rows.csv");

    await waitFor(() =>
      expect(h.snackbar).toHaveBeenCalledWith("Rows added to this dataset.", {
        variant: "success",
      }),
    );
    expect(h.refresh).toHaveBeenCalled();
    expect(h.close).toHaveBeenCalled();
    // Nothing waits for a Save version.
    expect(useChangeSetStore.getState().getOps(DATASET)).toEqual([]);
  });

  it("says why the server refused the file and stays open", async () => {
    // GeneralMethods.bad_request (tfc/utils/general_methods.py), as the
    // app's axios interceptor rejects it.
    const reason = "File size exceeds the 25 MB limit";
    h.post.mockRejectedValue({
      status: false,
      type: "validation_error",
      code: "invalid",
      detail: reason,
      message: reason,
      error: reason,
      result: reason,
      statusCode: 400,
    });

    await addFile();

    await waitFor(() =>
      expect(h.snackbar).toHaveBeenCalledWith(reason, { variant: "error" }),
    );
    expect(h.close).not.toHaveBeenCalled();
    expect(h.refresh).not.toHaveBeenCalled();
  });
});
