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

const h = vi.hoisted(() => ({
  post: vi.fn(),
  snackbar: vi.fn(),
  close: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({
  default: { post: (...args) => h.post(...args) },
  endpoints: { develop: { uploadDatasetRow: "/rows/" } },
}));
vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: (...args) => h.snackbar(...args),
}));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: vi.fn(),
  Events: {},
  PropertyName: {},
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

import ClassicRowUploadModal from "../ClassicRowUploadModal";

let client;
beforeEach(() => {
  vi.clearAllMocks();
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
});
afterEach(() => {
  cleanup();
  client.clear();
});

async function submit() {
  render(
    <QueryClientProvider client={client}>
      <ClassicRowUploadModal open onClose={h.close} datasetId="dataset-1" />
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByText("Choose fixture"));
  await screen.findByText("selected file");
  const buttons = screen.getAllByRole("button");
  fireEvent.click(buttons[buttons.length - 1]);
  await waitFor(() => expect(h.post).toHaveBeenCalledOnce());
}

describe("add rows from a file: refusal", () => {
  // The envelope of model_hub/views/utils/dataset_import_refusals.py. The row
  // upload route answers a plain 400 today (upload-file-write-mode.test.jsx);
  // the window reads this one if the route starts to send it.
  it("shows the cause and the next step from a refusal instead of the error toast", async () => {
    const data = {
      status: false,
      message: "File size exceeds the 25 MB limit",
      result: "File size exceeds the 25 MB limit",
      error: {
        type: "refusal",
        kind: "limit",
        code: "DATASET_IMPORT_TOO_LARGE",
        cause:
          "The file was not imported because it is larger than the 25 MB import limit.",
        next: "Split the data into files under 25 MB and import each one.",
      },
    };
    h.post.mockRejectedValue(
      Object.assign(new Error(data.message), {
        ...data,
        response: { status: 400, data },
      }),
    );

    await submit();

    const card = await screen.findByTestId("upload-refusal");
    expect(card.textContent).toContain(data.error.cause);
    expect(card.textContent).toContain(data.error.next);
    expect(card.textContent).toContain("DATASET_IMPORT_TOO_LARGE");
    expect(h.snackbar).not.toHaveBeenCalled();
    expect(h.close).not.toHaveBeenCalled();
  });

  it.each([
    ["file: The submitted file is empty.", "The submitted file is empty."],
    ["The file is not valid JSON.", "The file is not valid JSON."],
  ])("keeps the server's reason in the window: %s", async (result, shown) => {
    h.post.mockRejectedValue({ status: false, result, statusCode: 400 });

    await submit();

    expect(await screen.findByTestId("upload-error")).toHaveTextContent(
      new RegExp(`^${shown}$`),
    );
    expect(screen.getByRole("alert")).toHaveTextContent(shown);
    expect(h.snackbar).toHaveBeenCalledWith(shown, { variant: "error" });
    expect(h.close).not.toHaveBeenCalled();
  });

  it("drops the reason once the file is sent again", async () => {
    h.post.mockRejectedValueOnce({ result: "file: Empty.", statusCode: 400 });
    await submit();
    await screen.findByTestId("upload-error");

    h.post.mockReturnValue(new Promise(() => {}));
    const buttons = screen.getAllByRole("button");
    fireEvent.click(buttons[buttons.length - 1]);

    await waitFor(() =>
      expect(screen.queryByTestId("upload-error")).toBeNull(),
    );
  });

  it("keeps a failure on the error toast", async () => {
    h.post.mockRejectedValue(
      Object.assign(new Error("Request failed"), {
        result: "Something broke.",
        response: { status: 500, data: { result: "Something broke." } },
      }),
    );

    await submit();

    await waitFor(() =>
      expect(h.snackbar).toHaveBeenCalledWith("Something broke.", {
        variant: "error",
      }),
    );
    expect(screen.queryByTestId("upload-refusal")).toBeNull();
  });
});
