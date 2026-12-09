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
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";

const mocks = vi.hoisted(() => ({
  post: vi.fn(),
  get: vi.fn(),
  content:
    "ticket,question,answer,locale,labels,partition,private\n007,Hello,Hi,en,red|blue,train,hidden\n",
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
        const file = new File([mocks.content], "roles.csv");
        file.text = async () => mocks.content;
        onDrop([file]);
      }}
    >
      Choose fixture
    </button>
  ),
}));

import UploadFileModal from "../UploadFileModal";
import { uploadServerBlock } from "../uploadBody";

let client;
beforeEach(() => {
  vi.clearAllMocks();
  setLaunchOverrideForTest({
    showUnreleased: false,
    launch: true,
    madeReal: ["dataset.imports.columnRoles"],
  });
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
  setLaunchOverrideForTest(null);
});

async function mountUpload() {
  render(
    <QueryClientProvider client={client}>
      <UploadFileModal open onClose={vi.fn()} refreshGrid={vi.fn()} />
    </QueryClientProvider>,
  );
  fireEvent.change(screen.getByLabelText("Name"), {
    target: { value: "Mapped import" },
  });
  fireEvent.click(screen.getByText("Choose fixture"));
  return screen.findByRole("button", { name: "Import 1 row" });
}
async function chooseRole(column, label) {
  fireEvent.mouseDown(
    screen.getByRole("combobox", { name: `Role of ${column}` }),
  );
  fireEvent.click(await screen.findByRole("option", { name: label }));
}

describe("file column role upload", () => {
  it("posts all seven roles through the existing real upload lifecycle", async () => {
    const submit = await mountUpload();
    for (const [column, label] of Object.entries({
      ticket: "ID",
      question: "Input",
      answer: "Expected",
      locale: "Metadata",
      labels: "Tags",
      partition: "Split",
      private: "Ignore",
    })) {
      await chooseRole(column, label);
    }
    await waitFor(() => expect(submit).not.toBeDisabled());
    fireEvent.click(submit);
    await waitFor(() => expect(mocks.post).toHaveBeenCalledOnce());
    const [url, body] = mocks.post.mock.calls[0];
    expect(url).toBe("/model-hub/develops/create-dataset-from-local-file/");
    expect(JSON.parse(body.get("column_roles"))).toEqual({
      ticket: "id",
      question: "input",
      answer: "expected",
      locale: "metadata",
      labels: "tags",
      partition: "split",
      private: "ignore",
    });
    expect(body.get("file").name).toBe("roles.csv");
    expect(body.has("import_options")).toBe(false);
    await waitFor(() => expect(mocks.get).toHaveBeenCalled());
  });

  it("blocks ambiguous identifiers before any request", async () => {
    const submit = await mountUpload();
    await chooseRole("ticket", "ID");
    await chooseRole("question", "ID");
    expect(submit).toBeDisabled();
    expect(screen.getByTestId("upload-server-block")).toHaveTextContent(
      "Choose only one ID column.",
    );
    expect(mocks.post).not.toHaveBeenCalled();
  });

  it.each(["id", "tags", "split"])(
    "refuses repeated %s roles in supported uploads",
    (role) => {
      expect(
        uploadServerBlock(
          { roles: { a: role, b: role }, columns: ["a", "b"] },
          false,
        ),
      ).toBe(
        `Choose only one ${{ id: "ID", tags: "Tags", split: "Split" }[role]} column.`,
      );
    },
  );

  it("keeps the launch gate even when the schema declares roles", async () => {
    setLaunchOverrideForTest({
      showUnreleased: false,
      launch: true,
      madeReal: [],
    });
    await mountUpload();
    expect(
      screen.queryByRole("combobox", { name: "Role of ticket" }),
    ).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Import 1 row" }));
    await waitFor(() => expect(mocks.post).toHaveBeenCalledOnce());
    expect(mocks.post.mock.calls[0][1].has("column_roles")).toBe(false);
  });
});
