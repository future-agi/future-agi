/* eslint-disable react/prop-types */
import React from "react";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { beforeEach, describe, expect, it, vi } from "vitest";
import AddCustomModal from "../AddCustomModal";

const mocks = vi.hoisted(() => ({ post: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { post: mocks.post, get: vi.fn(), patch: vi.fn() },
  endpoints: {
    settings: {
      customModal: {
        createCustomModal: "/model-hub/custom_models/create/",
        editCustomModel: "/model-hub/custom_models/edit/",
      },
    },
  },
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/utils/Mixpanel", () => ({ trackEvent: vi.fn(), Events: {} }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/image", () => ({ default: () => null }));
// Only Monaco itself is replaced (it needs a browser worker): the field around
// it is real, so the test reads the sentence a person sees under the editor.
vi.mock("@monaco-editor/react", () => {
  const Editor = ({ value, onChange }) => (
    <textarea
      aria-label="Credentials"
      value={value ?? ""}
      onChange={(event) => onChange(event.target.value)}
    />
  );
  return { Editor, default: Editor, loader: { config: vi.fn() } };
});

const NOT_JSON =
  /This is not valid JSON\. Check the commas, quotes and brackets\./;
const addButton = () =>
  screen.getByRole("button", { name: "Add custom model" });

async function change(label, value) {
  await act(async () => {
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
  });
}

async function openJsonTab(provider, { prices = true } = {}) {
  render(<AddCustomModal open onClose={vi.fn()} onRefresh={vi.fn()} />);
  fireEvent.click(screen.getByLabelText(/Model Provider/));
  fireEvent.click(await screen.findByText(provider, { exact: true }));
  if (prices) {
    await change("Model Name", "team-model");
    await change("Input Token Cost Per Million Tokens", "0");
    await change("Output Token Cost Per Million Tokens", "1.5");
  }
  fireEvent.click(screen.getByRole("tab", { name: "JSON" }));
  await screen.findByLabelText("Credentials");
}

async function submitForm() {
  await act(async () => {
    fireEvent.submit(addButton().closest("form"));
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  // CustomAIModelCreateView's success answer.
  mocks.post.mockResolvedValue({
    data: {
      status: true,
      result: { status: "success", message: "", data: { id: "model-1" } },
    },
  });
});

describe("Add Model, JSON tab: text that cannot be read is never sent", () => {
  it.each([
    ["a comma too many", '{"key":"abc","api_base":"http://host/v1",}'],
    ["a missing colon", '{"key" "abc"}'],
    ["a missing closing brace", '{"key":"abc","api_base":"http://host/v1"'],
    ["no braces", '"key":"abc","api_base":"http://host/v1"'],
    ["a list", '["abc"]'],
    ["a quoted text", '"abc"'],
  ])("OpenAI refuses %s", async (_name, text) => {
    await openJsonTab("Open AI");
    await change("Credentials", text);

    expect(await screen.findByText(NOT_JSON)).toBeVisible();
    expect(addButton()).toBeDisabled();
    await submitForm();
    expect(mocks.post).not.toHaveBeenCalled();
  });

  it.each(["AWS Bedrock", "AWS Sagemaker", "Azure"])(
    "%s refuses a comma too many and a text that is no JSON",
    async (provider) => {
      await openJsonTab(provider);
      for (const text of ['{"api_key":"abc",}', "abc"]) {
        // eslint-disable-next-line no-await-in-loop
        await change("Credentials", text);
        // eslint-disable-next-line no-await-in-loop
        expect(await screen.findByText(NOT_JSON)).toBeVisible();
        expect(addButton()).toBeDisabled();
      }
      await submitForm();
      expect(mocks.post).not.toHaveBeenCalled();
    },
  );

  it.each(["Open AI", "AWS Bedrock", "AWS Sagemaker", "Azure"])(
    "%s says so too while the prices are still empty",
    async (provider) => {
      await openJsonTab(provider, { prices: false });
      await change("Credentials", '{"api_key":"abc",}');

      expect(await screen.findByText(NOT_JSON)).toBeVisible();
      expect(addButton()).toBeDisabled();
    },
  );

  it.each([
    [
      "Open AI",
      "openai",
      { key: "synthetic-key", api_base: "http://host.example/v1" },
    ],
    [
      "AWS Bedrock",
      "bedrock",
      { key: "synthetic-key", aws_region_name: "us-east-1" },
    ],
    [
      "Azure",
      "azure",
      { api_base: "https://team.example", api_key: "synthetic-key" },
    ],
  ])("%s sends readable JSON as it is", async (provider, id, config) => {
    await openJsonTab(provider);
    await change("Credentials", JSON.stringify(config, null, 2));
    await waitFor(() => expect(addButton()).toBeEnabled());
    fireEvent.click(addButton());

    await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1));
    expect(mocks.post.mock.calls[0][1]).toMatchObject({
      model_provider: id,
      config_json: config,
    });
  });

  it.each(["sk-synthetic_key-01.A/b+c=", "123456"])(
    "OpenAI still takes the plain key %s",
    async (key) => {
      await openJsonTab("Open AI");
      await change("Credentials", `${key}\n`);
      await waitFor(() => expect(addButton()).toBeEnabled());
      fireEvent.click(addButton());

      await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1));
      expect(mocks.post.mock.calls[0][1].config_json).toEqual({ key });
    },
  );

  it("does not hold up the Form tab with broken JSON left behind", async () => {
    await openJsonTab("Open AI");
    await change("Credentials", '{"key" "abc"}');
    await waitFor(() => expect(addButton()).toBeDisabled());

    fireEvent.click(screen.getByRole("tab", { name: "Form" }));
    await change("API Key", "synthetic-key");
    await waitFor(() => expect(addButton()).toBeEnabled());
    fireEvent.click(addButton());

    await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1));
    expect(mocks.post.mock.calls[0][1].config_json.key).toBe("synthetic-key");
  });
});
