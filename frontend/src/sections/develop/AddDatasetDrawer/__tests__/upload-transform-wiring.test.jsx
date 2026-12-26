/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Controller } from "react-hook-form";

const mocks = vi.hoisted(() => ({
  post: vi.fn(),
  get: vi.fn(),
  accepted: true,
  shown: true,
  file: null,
}));
vi.mock("src/utils/axios", () => ({
  default: { post: mocks.post, get: mocks.get },
  endpoints: {
    develop: {
      uploadDatasetLocalFile:
        "/model-hub/develops/create-dataset-from-local-file/",
    },
  },
}));
// Supported contract witness, not a launch claim or a generated-contract bypass.
vi.mock("src/api/contracts/strictBody", () => ({
  acceptedFields: () =>
    mocks.accepted
      ? ["file", "new_dataset_name", "model_type", "import_options"]
      : [],
}));
vi.mock("src/launch/launchSwitch", () => ({
  showUnreleasedParts: () => false,
  isSurfaceShown: () => mocks.shown,
  launchState: () => ({
    launch: true,
    madeReal: new Set(["dataset.imports.transforms"]),
  }),
}));
vi.mock("src/utils/prototype", () => ({
  isPrototypeMode: () => false,
  prototypeModeFromEnv: () => false,
}));
vi.mock("react-router", () => ({ useNavigate: () => vi.fn() }));
vi.mock("src/sections/common/ux/toast", () => ({ notify: vi.fn() }));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => children,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../UploadedFileIllustration", () => ({ default: () => null }));
vi.mock("src/components/custom-dialog", () => ({ ConfirmDialog: () => null }));
vi.mock("src/sections/develop-detail/Common/HelperText", () => ({
  default: () => null,
}));
vi.mock("src/components/FormTextField/FormTextFieldV2", () => ({
  default: ({ control, fieldName, label }) => (
    <Controller
      name={fieldName}
      control={control}
      render={({ field }) => <input aria-label={label} {...field} />}
    />
  ),
}));
vi.mock("src/components/hook-form", () => ({
  RHFUpload: ({ onDrop }) => (
    <button onClick={() => onDrop([mocks.file])}>Choose fixture</button>
  ),
}));

import UploadFileModal from "../UploadFileModal";

const source = 'reference,payload\n007,"{""score"":3,""ok"":true}"\n';
let client;
beforeEach(() => {
  vi.clearAllMocks();
  mocks.accepted = true;
  mocks.shown = true;
  mocks.file = new File([source], "records.csv", { type: "text/csv" });
  mocks.file.text = async () => source;
  mocks.post.mockResolvedValue({
    data: { result: { dataset_id: "imported", processing_status: "queued" } },
  });
  mocks.get.mockResolvedValue({
    data: { result: { processing_status: "processing", is_processing: true } },
  });
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
});
afterEach(() => {
  cleanup();
  client.clear();
});

async function mountUpload() {
  render(
    <QueryClientProvider client={client}>
      <UploadFileModal open onClose={vi.fn()} />
    </QueryClientProvider>,
  );
  fireEvent.change(screen.getByLabelText("Name"), {
    target: { value: "Transformed records" },
  });
  fireEvent.click(screen.getByText("Choose fixture"));
  return screen.findByRole("button", { name: "Import 1 row" });
}
const previewValues = () =>
  within(screen.getByRole("table", { name: "File preview" }))
    .getAllByRole("cell")
    .map((cell) => cell.textContent);

describe("transform upload wiring", () => {
  it("submits reversible preview selections and the untouched file through the upload lifecycle", async () => {
    const submit = await mountUpload();
    expect(previewValues()).toEqual(["1", "007", '{"score":3,"ok":true}']);
    const parseJson = screen.getByLabelText("Read JSON inside text cells");
    const flatten = screen.getByLabelText("Flatten nested objects");
    fireEvent.click(parseJson);
    fireEvent.click(flatten);
    await waitFor(() =>
      expect(previewValues()).toEqual(["1", "007", "3", "true"]),
    );
    fireEvent.click(flatten);
    fireEvent.click(parseJson);
    await waitFor(() =>
      expect(previewValues()).toEqual(["1", "007", '{"score":3,"ok":true}']),
    );
    expect(mocks.post).not.toHaveBeenCalled();
    fireEvent.click(parseJson);
    fireEvent.click(flatten);
    await waitFor(() =>
      expect(previewValues()).toEqual(["1", "007", "3", "true"]),
    );
    fireEvent.click(submit);
    await waitFor(() => expect(mocks.post).toHaveBeenCalledOnce());
    const [path, body] = mocks.post.mock.calls[0];
    expect(path).toBe("/model-hub/develops/create-dataset-from-local-file/");
    expect([...body.keys()]).toEqual([
      "new_dataset_name",
      "model_type",
      "file",
      "import_options",
    ]);
    expect(body.get("new_dataset_name")).toBe("Transformed records");
    expect(body.get("model_type")).toBe("GenerativeLLM");
    expect(body.get("file")).toBe(mocks.file);
    expect(await body.get("file").text()).toBe(source);
    expect(JSON.parse(body.get("import_options"))).toEqual({
      flatten: true,
      parse_json: true,
    });
    await waitFor(() => expect(mocks.get).toHaveBeenCalled());
    expect(submit).toBeDisabled();
  });

  it.each(["accepted", "shown"])(
    "keeps the %s boundary in the mounted upload dialog",
    async (boundary) => {
      mocks[boundary] = false;
      const submit = await mountUpload();
      expect(screen.queryByLabelText("Flatten nested objects")).toBeNull();
      expect(screen.queryByLabelText("Read JSON inside text cells")).toBeNull();
      expect(previewValues()).toEqual(["1", "007", '{"score":3,"ok":true}']);
      fireEvent.click(submit);
      await waitFor(() => expect(mocks.post).toHaveBeenCalledOnce());
      expect(mocks.post.mock.calls[0][1].has("import_options")).toBe(false);
      expect(mocks.post.mock.calls[0][1].get("file")).toBe(mocks.file);
    },
  );
});
