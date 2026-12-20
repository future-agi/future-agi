/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Controller } from "react-hook-form";

const mocks = vi.hoisted(() => ({
  post: vi.fn(),
  get: vi.fn(),
  notify: vi.fn(),
  snackbar: vi.fn(),
  navigate: vi.fn(),
  close: vi.fn(),
  refresh: vi.fn(),
  filename: "data.csv",
  content: "input\nhello\n",
}));
vi.mock("src/utils/axios", () => ({
  default: { post: mocks.post, get: mocks.get },
  endpoints: { develop: { uploadDatasetLocalFile: "/upload/" } },
}));
vi.mock("react-router", () => ({ useNavigate: () => mocks.navigate }));
vi.mock("src/utils/prototype", () => ({
  isPrototypeMode: () => false,
  prototypeModeFromEnv: () => false,
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: mocks.notify }));
vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: mocks.snackbar,
}));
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
vi.mock("../ImportFileExtras", () => ({ default: () => null }));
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
    <button
      onClick={() => {
        const file = new File([mocks.content], mocks.filename);
        file.text = async () => mocks.content;
        onDrop([file]);
      }}
    >
      Choose fixture
    </button>
  ),
}));

import UploadFileModal from "../UploadFileModal";

let client;
beforeEach(() => {
  vi.clearAllMocks();
  mocks.filename = "data.csv";
  mocks.content = "input\nhello\n";
  mocks.notify.mockReturnValue({ undone: Promise.resolve(false) });
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
});
afterEach(() => {
  cleanup();
  client.clear();
});

const refusalError = (envelope, legacy = {}) => {
  const data = {
    status: false,
    type: "invalid_request_error",
    code: "bad_request",
    message: "File size exceeds the maximum allowed limit of 25 MB.",
    detail: "File size exceeds the maximum allowed limit of 25 MB.",
    result: "File size exceeds the maximum allowed limit of 25 MB.",
    ...legacy,
    error: { type: "refusal", ...envelope },
  };
  // The shared client rejects with the response body spread into the error.
  return Object.assign(new Error(data.message), {
    ...data,
    response: { status: 400, data },
  });
};

async function submitUpload() {
  render(
    <QueryClientProvider client={client}>
      <UploadFileModal open onClose={mocks.close} />
    </QueryClientProvider>,
  );
  fireEvent.change(screen.getByLabelText("Name"), {
    target: { value: "Import test" },
  });
  fireEvent.click(screen.getByText("Choose fixture"));
  const submit = await screen.findByRole("button", { name: "Import 1 row" });
  await waitFor(() => expect(submit).not.toBeDisabled());
  fireEvent.click(submit);
  await waitFor(() => expect(mocks.post).toHaveBeenCalledOnce());
}

describe("upload refusal", () => {
  it("shows the cause and the next step from a refusal instead of a generic error", async () => {
    mocks.post.mockRejectedValue(
      refusalError({
        kind: "limit",
        code: "DATASET_IMPORT_TOO_LARGE",
        cause:
          "The file was not imported because it is larger than the 25 MB import limit.",
        next: "Split the data into files under 25 MB and import each one.",
      }),
    );

    await submitUpload();

    const card = await screen.findByTestId("upload-refusal");
    expect(card.textContent).toContain(
      "The file was not imported because it is larger than the 25 MB import limit.",
    );
    expect(card.textContent).toContain(
      "Split the data into files under 25 MB and import each one.",
    );
    expect(card.textContent).toContain("DATASET_IMPORT_TOO_LARGE");
    expect(mocks.snackbar).not.toHaveBeenCalled();
    expect(screen.queryByText(/Failed to upload dataset/)).toBeNull();
    expect(mocks.close).not.toHaveBeenCalled();
  });

  it("renders refusal text as plain text, never markup", async () => {
    mocks.post.mockRejectedValue(
      refusalError({
        kind: "input",
        code: "DATASET_IMPORT_MAPPING_INVALID",
        cause: "The column mapping <b>does not</b> match the file.",
        next: "Fix the [mapping](http://example.test) and upload again.",
      }),
    );

    await submitUpload();

    const card = await screen.findByTestId("upload-refusal");
    expect(card.querySelector("b")).toBeNull();
    expect(card.querySelector("a")).toBeNull();
    expect(card.textContent).toContain(
      "The column mapping <b>does not</b> match the file.",
    );
    expect(card.textContent).toContain(
      "Fix the [mapping](http://example.test) and upload again.",
    );
  });

  it("keeps a failure on the error toast", async () => {
    const failure = Object.assign(new Error("Request failed"), {
      status: false,
      message: "Something broke on the server.",
      response: { status: 500, data: { message: "Something broke." } },
    });
    mocks.post.mockRejectedValue(failure);

    await submitUpload();

    await waitFor(() => expect(mocks.snackbar).toHaveBeenCalledOnce());
    expect(mocks.snackbar.mock.calls[0][1]).toEqual({ variant: "error" });
    expect(screen.queryByTestId("upload-refusal")).toBeNull();
  });
});
