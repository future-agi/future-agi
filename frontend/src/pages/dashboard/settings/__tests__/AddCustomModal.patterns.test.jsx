import React from "react";
import PropTypes from "prop-types";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { OPENAPI_CONTRACT } from "src/api/contracts/openapi-contract.generated";
import AddCustomModal from "../AddCustomModal";

const mocks = vi.hoisted(() => ({ post: vi.fn(), snackbar: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { post: mocks.post, get: vi.fn(), patch: vi.fn() },
  endpoints: {
    settings: {
      customModal: {
        createCustomModal: "/custom_models/create/",
        editCustomModel: "/custom_models/edit/",
      },
    },
  },
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: mocks.snackbar,
}));
vi.mock("src/utils/Mixpanel", () => ({ trackEvent: vi.fn(), Events: {} }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/image", () => ({ default: () => null }));
// Monaco needs a browser worker; keep react-hook-form's real controlled value.
vi.mock("src/components/form-code-editor", async () => {
  const { Controller } = await import("react-hook-form");
  return {
    // eslint-disable-next-line react/prop-types
    FormCodeEditor: ({ control, fieldName }) => (
      <Controller
        control={control}
        name={fieldName}
        render={({ field }) => <textarea aria-label={fieldName} {...field} />}
      />
    ),
  };
});

// The page keeps the form mounted and only opens and closes it (AIProviders).
function Page({ onClosed }) {
  const [open, setOpen] = React.useState(true);
  return (
    <>
      <button type="button" onClick={() => setOpen(true)}>
        Create custom model
      </button>
      <AddCustomModal
        open={open}
        onClose={() => {
          setOpen(false);
          onClosed();
        }}
        data={null}
        edit={false}
      />
    </>
  );
}
Page.propTypes = { onClosed: PropTypes.func.isRequired };

function renderPage() {
  const onClosed = vi.fn();
  render(
    <QueryClientProvider
      client={
        new QueryClient({
          defaultOptions: {
            queries: { retry: false },
            mutations: { retry: false },
          },
        })
      }
    >
      <Page onClosed={onClosed} />
    </QueryClientProvider>,
  );
  return onClosed;
}

async function change(label, value) {
  await act(async () =>
    fireEvent.change(screen.getByLabelText(label), { target: { value } }),
  );
}

async function fill(fields) {
  for (const [label, value] of fields) {
    // Each entry may change what the form shows next.
    // eslint-disable-next-line no-await-in-loop
    await change(label, value);
  }
}

async function addModel() {
  const submit = screen.getByRole("button", { name: "Add custom model" });
  await waitFor(() => expect(submit).toBeEnabled());
  fireEvent.click(submit);
  await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1));
}

const AWS_FIELDS = [
  ["Access Key ID", "synthetic-access-key-id"],
  ["Secret Access Key", "synthetic-secret-access-key"],
  ["Region Name", "us-east-1"],
];
const AWS_CONFIG = {
  aws_access_key_id: "synthetic-access-key-id",
  aws_secret_access_key: "synthetic-secret-access-key",
  aws_region_name: "us-east-1",
};
const SERVICE_ACCOUNT = {
  type: "service_account",
  project_id: "my-gcp-project",
  private_key: "synthetic-private-key",
  client_email: "synthetic@my-gcp-project.iam.gserviceaccount.com",
};

// The same bodies are followed through the real server, from create to delete,
// in futureagi/model_hub/tests/test_custom_models_api.py (SETTINGS_PAGE_MODELS).
const PROVIDERS = [
  [
    "Open AI",
    "openai",
    [["API Key", "synthetic-openai-key"]],
    { key: "synthetic-openai-key", api_base: "" },
  ],
  [
    "Open AI",
    "openai",
    [
      ["API Key", "synthetic-openai-key"],
      ["Enter Base URL (optional)", "https://llm.example.test/v1"],
    ],
    { key: "synthetic-openai-key", api_base: "https://llm.example.test/v1" },
  ],
  ["AWS Bedrock", "bedrock", AWS_FIELDS, AWS_CONFIG],
  ["AWS Sagemaker", "sagemaker", AWS_FIELDS, AWS_CONFIG],
  [
    "Vertex AI",
    "vertex_ai",
    [
      ["vertexCredentialJson", JSON.stringify(SERVICE_ACCOUNT)],
      ["Location (optional)", "us-central1"],
    ],
    { ...SERVICE_ACCOUNT, location: "us-central1" },
  ],
  [
    "Azure",
    "azure",
    [
      ["API Base", "https://my-resource.services.ai.azure.com"],
      ["API Key", "synthetic-azure-key"],
    ],
    {
      api_base: "https://my-resource.services.ai.azure.com",
      api_key: "synthetic-azure-key",
      azure_endpoint_type: "foundry",
    },
  ],
];

const acceptedFields = Object.keys(
  OPENAPI_CONTRACT.definitions.CustomAIModelCreateRequest.properties,
);

beforeEach(() => {
  mocks.snackbar.mockReset();
  // CustomAIModelCreateView (model_hub/views/custom_model.py).
  mocks.post.mockReset().mockResolvedValue({
    data: {
      status: true,
      result: {
        status: "success",
        message: "acme-model Model created successfully",
        data: { id: "d0ae91fc-33a9-4f0d-af45-7d3f6d9ed772" },
      },
    },
  });
});

describe("Add Model", () => {
  it.each(PROVIDERS)(
    "sends a %s model with only the fields the server accepts",
    async (label, provider, fields, config) => {
      const onClosed = renderPage();
      fireEvent.click(screen.getByLabelText(/Model Provider/));
      fireEvent.click(await screen.findByText(label, { exact: true }));
      await fill([
        ["Model Name", "acme-model"],
        ["Input Token Cost Per Million Tokens", "0"],
        ["Output Token Cost Per Million Tokens", "1.5"],
        ...fields,
      ]);
      await addModel();

      const [url, body] = mocks.post.mock.calls[0];
      expect(url).toBe("/custom_models/create/");
      // The server refuses the whole request for one unknown field.
      expect(
        Object.keys(body).filter((field) => !acceptedFields.includes(field)),
      ).toEqual([]);
      expect(body).toEqual({
        model_name: "acme-model",
        model_provider: provider,
        input_token_cost: 0,
        output_token_cost: 1.5,
        match_pattern: "",
        match_priority: 0,
        config_json: config,
      });
      await waitFor(() => expect(onClosed).toHaveBeenCalledTimes(1));
      expect(mocks.snackbar).toHaveBeenCalledExactlyOnceWith(
        "Model has been added",
        { variant: "success" },
      );
    },
  );

  it("sends a model at its own address, and starts the next one from an empty form", async () => {
    const onClosed = renderPage();
    fireEvent.click(screen.getByLabelText("Configure Custom Model"));
    await fill([
      [/Model Name/, "acme-http"],
      [/Input Token Cost Per Million Tokens/, "0"],
      [/Output Token Cost Per Million Tokens/, "1.5"],
      [/API Base URL/, "https://example.test/v1/chat/completions"],
      ["Custom Key", "x_api_key"],
      ["Custom Value", "synthetic-header-key"],
    ]);
    expect(screen.getByLabelText("Custom Value")).toHaveAttribute(
      "type",
      "password",
    );
    await addModel();
    expect(mocks.post.mock.calls[0][1]).toEqual({
      model_name: "acme-http",
      model_provider: "custom",
      input_token_cost: 0,
      output_token_cost: 1.5,
      match_pattern: "",
      match_priority: 0,
      config_json: {
        api_base: "https://example.test/v1/chat/completions",
        custom_provider: true,
        headers: { x_api_key: "synthetic-header-key" },
      },
    });

    await waitFor(() => expect(onClosed).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect(screen.queryByLabelText("Configure Custom Model")).toBeNull(),
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Create custom model" }),
    );
    expect(
      await screen.findByRole("button", { name: "Add custom model" }),
    ).toBeDisabled();
    // No provider is chosen yet, so nothing of the saved model is on screen.
    expect(screen.queryByLabelText("Model Name")).toBeNull();
    fireEvent.click(screen.getByLabelText("Configure Custom Model"));
    expect(screen.getByLabelText(/Model Name/)).toHaveValue("");
    expect(screen.getByLabelText(/API Base URL/)).toHaveValue("");
    expect(screen.getByLabelText("Custom Value")).toHaveValue("");
  });

  it("sends the pattern and priority, and holds an invalid one back", async () => {
    renderPage();
    fireEvent.click(screen.getByLabelText(/Model Provider/));
    fireEvent.click(await screen.findByText("Open AI", { exact: true }));
    await fill([
      ["Model Name", "acme-provider"],
      ["Input Token Cost Per Million Tokens", "0"],
      ["Output Token Cost Per Million Tokens", "1.5"],
      ["API Key", "synthetic-openai-key"],
    ]);
    expect(screen.getByLabelText("Also price models matching")).toHaveValue("");
    expect(screen.getByLabelText("Match priority")).toHaveValue(0);

    const submit = screen.getByRole("button", { name: "Add custom model" });
    await change("Also price models matching", "acme-?");
    expect(submit).toBeDisabled();
    await change("Also price models matching", "acme-*");
    await change("Match priority", "2.5");
    expect(submit).toBeDisabled();
    await change("Match priority", "7");
    await addModel();
    expect(mocks.post.mock.calls[0][1]).toMatchObject({
      model_name: "acme-provider",
      match_pattern: "acme-*",
      match_priority: 7,
      input_token_cost: 0,
      output_token_cost: 1.5,
    });
  });

  it("keeps an invalid pattern visible and correctable after switching to a model at its own address", async () => {
    renderPage();
    fireEvent.click(screen.getByLabelText(/Model Provider/));
    fireEvent.click(await screen.findByText("Open AI", { exact: true }));
    await change("Also price models matching", "acme-?");
    fireEvent.click(screen.getByLabelText("Configure Custom Model"));
    await fill([
      [/Model Name/, "acme-http"],
      [/Input Token Cost Per Million Tokens/, "0"],
      [/Output Token Cost Per Million Tokens/, "1.5"],
      [/API Base URL/, "https://example.test/v1/chat/completions"],
      ["Custom Key", "x_api_key"],
      ["Custom Value", "synthetic-header-key"],
    ]);
    expect(screen.getByLabelText("Also price models matching")).toHaveValue(
      "acme-?",
    );
    expect(
      screen.getByRole("button", { name: "Add custom model" }),
    ).toBeDisabled();
    await change("Also price models matching", "acme-*");
    await addModel();
    expect(mocks.post.mock.calls[0][1]).toMatchObject({
      model_name: "acme-http",
      model_provider: "custom",
      match_pattern: "acme-*",
      match_priority: 0,
    });
  });
});
