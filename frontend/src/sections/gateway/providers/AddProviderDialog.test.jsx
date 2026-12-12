import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  userEvent,
  waitFor,
} from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  DEFAULT_API_PATH_PREFIX,
  apiFormatLabel,
  getApiPathPrefix,
  isSystemOneFormat,
  normalizeApiFormat,
  parseTimeoutSeconds,
  withApiPathPrefix,
} from "./utils";
import {
  DECISIONS_ONLY_TAG,
  RESPONSES_ONLY_TAG,
  SYSTEM_ONE_MODELS_HELP,
} from "./modelCompatibility";
import { providerDisplayName } from "./providerDisplayName";
import AddProviderDialog from "./AddProviderDialog";
import ProviderConfigView from "./ProviderConfigView";

const { updateMutate, fetchMutate, fetchState, refreshState, snackbars } =
  vi.hoisted(() => ({
    updateMutate: vi.fn(),
    fetchMutate: vi.fn(),
    // Mutable so a test can render the dialog mid-fetch.
    fetchState: { isPending: false },
    // Whether the post-save config re-read failed.
    refreshState: { failed: false },
    snackbars: [],
  }));

vi.mock("./hooks/useGatewayConfig", () => ({
  gatewayConfigRefreshFailed: () => refreshState.failed,
  // ProviderConfigView, which one test renders, also takes the remove hook.
  useRemoveProvider: () => ({ isPending: false, mutate: () => {} }),
  useUpdateProvider: () => ({
    mutate: updateMutate,
    isPending: false,
    isError: false,
    error: null,
  }),
  useFetchProviderModels: () => ({
    mutate: fetchMutate,
    isPending: fetchState.isPending,
  }),
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: (message, options) => snackbars.push({ message, options }),
}));

// Responses land on a later task, as a real request does; a synchronous mock
// closes the window the dialog's ordering bugs live in.
const deferred =
  (impl) =>
  (...args) =>
    setTimeout(() => impl(...args), 0);

// The dialog reads the query cache to tell a clean save from one whose
// follow-up re-read failed, so it needs a client in scope.
const withClient = (ui) => (
  <QueryClientProvider client={new QueryClient()}>{ui}</QueryClientProvider>
);

const renderCreateDialog = () =>
  render(
    withClient(<AddProviderDialog open onClose={vi.fn()} gatewayId="gw-1" />),
  );

const renderEditDialogFor = (name, config) =>
  render(
    withClient(
      <AddProviderDialog
        open
        onClose={vi.fn()}
        gatewayId="gw-1"
        provider={{ name, config }}
      />,
    ),
  );

const renderEditDialog = (config) => renderEditDialogFor("openai", config);

describe("parseTimeoutSeconds", () => {
  it("normalizes Gateway provider timeout text to integer seconds", () => {
    expect(parseTimeoutSeconds("45")).toBe(45);
    expect(parseTimeoutSeconds("45s")).toBe(45);
    expect(parseTimeoutSeconds("2m")).toBe(120);
    expect(parseTimeoutSeconds("1500ms")).toBe(2);
    expect(parseTimeoutSeconds("")).toBeNull();
    expect(parseTimeoutSeconds("soon")).toBeNull();
    expect(parseTimeoutSeconds("0s")).toBeNull();
  });
});

describe("AddProviderDialog validation", () => {
  beforeEach(() => {
    updateMutate.mockReset();
    fetchState.isPending = false;
    refreshState.failed = false;
    snackbars.length = 0;
    // The dialog fetches the provider's models when it opens in edit mode.
    fetchMutate.mockReset();
    fetchMutate.mockImplementation(
      deferred((_vars, opts) =>
        opts?.onSuccess?.({ models: ["gpt-4o", "gpt-4o-mini"] }),
      ),
    );
  });

  it("offers Vertex with pasted service-account JSON, without an API key or model fetch", async () => {
    renderCreateDialog();
    await userEvent.click(screen.getByLabelText(/^Provider/));
    await userEvent.click(
      screen.getByRole("option", { name: "Google Vertex AI" }),
    );

    fireEvent.change(screen.getByLabelText(/^Google Cloud project ID/), {
      target: { value: "demo-project" },
    });
    fireEvent.change(screen.getByLabelText(/^Service-account JSON/), {
      target: {
        value: JSON.stringify({
          type: "service_account",
          project_id: "demo-project",
          client_email: "demo@example.iam.gserviceaccount.com",
          private_key: "test-key",
          token_uri: "https://oauth2.googleapis.com/token",
        }),
      },
    });
    const modelInput = screen.getByPlaceholderText(/model IDs/i);
    await userEvent.type(modelInput, "vertex_ai/gemini-3.7-flash{enter}");
    await userEvent.click(screen.getByRole("button", { name: "Add Provider" }));

    expect(fetchMutate).not.toHaveBeenCalled();
    expect(updateMutate).toHaveBeenCalledTimes(1);
    const payload = updateMutate.mock.calls[0][0];
    expect(payload.name).toBe("vertex");
    expect(payload.config.api_format).toBe("gemini");
    expect(payload.config.gcp_project).toBe("demo-project");
    expect(payload.config.gcp_location).toBe("us-central1");
    expect(payload.config.models).toContain("vertex_ai/gemini-3.7-flash");
    expect(payload.config.service_account_json).toContain(
      '"type":"service_account"',
    );
    expect(payload.config).not.toHaveProperty("api_key");
  });

  it.each([
    [
      "https://aiplatform.eu.rep.googleapis.com/v1beta1/projects/demo-project/locations/eu",
      "eu",
    ],
    [
      "https://aiplatform.us.rep.googleapis.com/v1beta1/projects/demo-project/locations/us",
      "us",
    ],
    [
      "https://aiplatform.googleapis.com/v1beta1/projects/demo-project/locations/global",
      "global",
    ],
    [
      "https://europe-west3-aiplatform.googleapis.com/v1beta1/projects/demo-project/locations/europe-west3",
      "europe-west3",
    ],
  ])(
    "reads the Vertex project and location back from %s",
    async (baseUrl, location) => {
      renderEditDialogFor("vertex", {
        base_url: baseUrl,
        api_format: "gemini",
        models: ["vertex_ai/gemini-3.7-flash"],
      });

      expect(screen.getByLabelText(/^Google Cloud project ID/).value).toBe(
        "demo-project",
      );
      expect(screen.getByLabelText(/^Vertex AI location/).value).toBe(location);

      await userEvent.click(
        screen.getByRole("button", { name: "Save Changes" }),
      );
      expect(fetchMutate).not.toHaveBeenCalled();
      expect(updateMutate).toHaveBeenCalledTimes(1);
      expect(updateMutate.mock.calls[0][0].config).toMatchObject({
        gcp_project: "demo-project",
        gcp_location: location,
      });
    },
  );

  it("saves an edited provider whose stored timeout came back as a number", async () => {
    // A numeric default_timeout used to throw "trim is not a function".
    renderEditDialog({ default_timeout: 30, models: ["gpt-4o"] });

    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    expect(updateMutate).toHaveBeenCalledTimes(1);
    expect(updateMutate.mock.calls[0][0].config.default_timeout).toBe(30);
  });

  // A provider saved while a timeout of 0 or less was still accepted. Its
  // pool size has no input in the dialog.
  const legacyProvider = (savedTimeout) => ({
    default_timeout: savedTimeout,
    conn_pool_size: 16,
    models: ["gpt-4o"],
  });
  const LEGACY_TIMEOUTS = [0, -1];
  const TIMEOUT_REFUSED = /whole number of seconds/;

  // An edit of it sends no pool size; it asks to keep the stored one.
  const legacySaved = {
    default_timeout: -1,
    models: ["gpt-4o"],
    keep_conn_pool_size: true,
  };

  it.each(LEGACY_TIMEOUTS)(
    "keeps a saved timeout of %i and pool size on a model-only edit",
    async (savedTimeout) => {
      renderEditDialog(legacyProvider(savedTimeout));
      await userEvent.type(
        await screen.findByPlaceholderText(/Select models/i),
        "new-model",
      );
      await userEvent.click(
        screen.getByRole("button", { name: "Save Changes" }),
      );

      expect(screen.queryAllByText(TIMEOUT_REFUSED)).toEqual([]);
      expect(updateMutate).toHaveBeenCalledTimes(1);
      const { config } = updateMutate.mock.calls[0][0];
      expect(config).toMatchObject({
        ...legacySaved,
        default_timeout: savedTimeout,
        models: [...legacySaved.models, "new-model"],
      });
      expect(config).not.toHaveProperty("conn_pool_size");
    },
  );

  it("sends no display name, so a model-only edit keeps the saved one", async () => {
    // The config read shows a blank display name as the provider name;
    // sending that back would save it over the blank.
    renderEditDialog({ ...legacyProvider(-1), display_name: "openai" });
    await userEvent.type(
      await screen.findByPlaceholderText(/Select models/i),
      "new-model",
    );
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    expect(updateMutate).toHaveBeenCalledTimes(1);
    const sent = updateMutate.mock.calls[0][0].config;
    expect(sent.models).toEqual(["gpt-4o", "new-model"]);
    expect(sent).not.toHaveProperty("display_name");
  });

  it("saves a positive timeout typed over a legacy one", async () => {
    renderEditDialog(legacyProvider(-1));
    const timeoutField = screen.getByLabelText("Timeout");
    fireEvent.change(timeoutField, { target: { value: "30" } });
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    expect(updateMutate).toHaveBeenCalledTimes(1);
    expect(updateMutate.mock.calls[0][0].config).toMatchObject({
      ...legacySaved,
      default_timeout: 30,
    });
  });

  it("refuses a new timeout of 0 or less, yet saves the stored one typed back", async () => {
    renderEditDialog(legacyProvider(-1));
    const timeoutField = screen.getByLabelText("Timeout");
    const save = screen.getByRole("button", { name: "Save Changes" });

    fireEvent.change(timeoutField, { target: { value: "-2" } });
    await userEvent.click(save);
    expect(updateMutate).not.toHaveBeenCalled();
    expect(
      screen.getAllByText(/whole number of seconds.*got "-2"/),
    ).not.toHaveLength(0);

    fireEvent.change(timeoutField, { target: { value: "-1" } });
    await userEvent.click(save);
    expect(updateMutate).toHaveBeenCalledTimes(1);
    expect(updateMutate.mock.calls[0][0].config).toMatchObject(legacySaved);
  });

  it.each([
    [-1, 0],
    [0, 0],
    [7, 7],
  ])(
    "preserves the effective stored concurrency %i on a model-only edit",
    async (stored, expected) => {
      renderEditDialog({
        models: ["old-model"],
        default_timeout: 60,
        max_concurrent: stored,
      });
      await userEvent.type(
        await screen.findByPlaceholderText(/Select models/i),
        "new-model",
      );
      await userEvent.click(
        screen.getByRole("button", { name: "Save Changes" }),
      );
      expect(updateMutate.mock.calls[0][0].config).toMatchObject({
        models: ["old-model", "new-model"],
        max_concurrent: expected,
        default_timeout: 60,
      });
    },
  );

  it("does not normalize a newly entered negative concurrency on submit", async () => {
    renderEditDialog({
      models: ["existing"],
      default_timeout: 60,
      max_concurrent: 9,
    });
    fireEvent.change(screen.getByLabelText("Max Concurrent"), {
      target: { value: "-5" },
    });
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));
    expect(updateMutate.mock.calls[0][0].config.max_concurrent).toBe(-5);
  });

  // update-provider replaces the saved config whole. An edit asks the server
  // to keep the weight the provider stores when the save lands: a weight in
  // the config the dialog opened with may be stale.
  it.each([2.5, 0, "2.5"])(
    "asks to keep the stored weight on an edit, never sending %s",
    async (weight) => {
      renderEditDialog({ default_timeout: 30, models: ["gpt-4o"], weight });

      // Kept, not edited here.
      expect(screen.queryByLabelText(/weight/i)).toBeNull();
      await userEvent.click(
        screen.getByRole("button", { name: "Save Changes" }),
      );

      expect(updateMutate).toHaveBeenCalledTimes(1);
      const { config } = updateMutate.mock.calls[0][0];
      expect(config.keep_weight).toBe(true);
      expect(config).not.toHaveProperty("weight");
    },
  );

  it("asks to keep the weight on an edit of a provider read without one", async () => {
    renderEditDialog({ default_timeout: 30, models: ["gpt-4o"] });

    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    expect(updateMutate).toHaveBeenCalledTimes(1);
    const { config } = updateMutate.mock.calls[0][0];
    expect(config.keep_weight).toBe(true);
    expect(config).not.toHaveProperty("weight");
  });

  // Likewise the pool size, which has no input: one saved elsewhere after the
  // dialog opened is kept, not replaced by the one it opened with.
  it.each([8, 0, -1])(
    "asks to keep the stored pool size on an edit, never sending %s",
    async (pool) => {
      renderEditDialog({
        default_timeout: 30,
        models: ["gpt-4o"],
        conn_pool_size: pool,
      });

      // Kept, not edited here.
      expect(screen.queryByLabelText(/pool/i)).toBeNull();
      await userEvent.click(
        screen.getByRole("button", { name: "Save Changes" }),
      );

      expect(updateMutate).toHaveBeenCalledTimes(1);
      const { config } = updateMutate.mock.calls[0][0];
      expect(config.keep_conn_pool_size).toBe(true);
      expect(config).not.toHaveProperty("conn_pool_size");
    },
  );

  // A 400 from update-provider that refuses one field.
  const fieldRefusal = (field, message) => ({
    statusCode: 400,
    attr: field,
    details: { [field]: [message] },
    result: `${field}: ${message}`,
  });
  // The refusal of a stored weight the gateway push cannot send. Its message
  // names the range the weight has to be in.
  const WEIGHT_RANGE =
    "Enter a finite number from -1.7976931348623157e+308 to 1.7976931348623157e+308, inclusive.";
  const weightRangeRefusal = fieldRefusal("weight", WEIGHT_RANGE);

  it("drops a weight refusal that lands after its editor closed and another provider's opened", async () => {
    const providers = {
      openai: { default_timeout: 30, models: ["gpt-4o"] },
      anthropic: {
        api_format: "anthropic",
        default_timeout: 30,
        models: ["claude"],
      },
    };
    render(
      withClient(
        <ProviderConfigView gatewayId="gw-1" config={{ providers }} />,
      ),
    );
    const [editOpenai, editAnthropic] = screen.getAllByTitle("Edit provider");

    await userEvent.click(editOpenai);
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));
    expect(updateMutate).toHaveBeenCalledTimes(1);
    const [openaiSave, openaiHandlers] = updateMutate.mock.calls[0];
    expect(openaiSave.name).toBe("openai");

    // The openai editor closes before its save is answered.
    const cancel = screen.getByRole("button", { name: "Cancel" });
    await userEvent.click(cancel);
    await userEvent.click(editAnthropic);
    await act(async () => openaiHandlers.onError(weightRangeRefusal));

    expect(screen.queryByLabelText(/^Weight/)).toBeNull();
    expect(screen.queryByText(WEIGHT_RANGE)).toBeNull();

    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));
    expect(updateMutate).toHaveBeenCalledTimes(2);
    const anthropicSave = updateMutate.mock.calls[1][0];
    expect(anthropicSave.name).toBe("anthropic");
    expect(anthropicSave.config).toMatchObject({ keep_weight: true });
    expect(anthropicSave.config).not.toHaveProperty("weight");
  });

  // Saves an edit and answers that save with the weight refusal. Returns the
  // Weight field the refusal opens.
  const refuseStoredWeight = async () => {
    renderEditDialog({ default_timeout: 30, models: ["gpt-4o"] });
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));
    const [, saveHandlers] = updateMutate.mock.calls[0];
    await act(async () => saveHandlers.onError(weightRangeRefusal));
    return screen.getByRole("spinbutton", { name: "Weight" });
  };

  it.each([
    { typed: "0", sent: 0 },
    { typed: "9007199254740993", sent: "9007199254740993" },
  ])(
    "opens a Weight field with the refused range and sends $typed as typed",
    async ({ typed, sent }) => {
      const weightField = await refuseStoredWeight();
      const save = screen.getByRole("button", { name: "Save Changes" });
      expect(weightField).toHaveAttribute("aria-invalid", "true");
      expect(weightField).toHaveAccessibleDescription(WEIGHT_RANGE);

      // Left blank, the field holds the save back.
      await userEvent.click(save);
      expect(updateMutate).toHaveBeenCalledTimes(1);

      fireEvent.change(weightField, { target: { value: typed } });
      // Typing clears the error; the range stays as the field's hint.
      expect(weightField).not.toHaveAttribute("aria-invalid", "true");
      expect(weightField).toHaveAccessibleDescription(WEIGHT_RANGE);

      await userEvent.click(save);
      expect(updateMutate).toHaveBeenCalledTimes(2);
      const resent = updateMutate.mock.calls[1][0].config;
      expect(resent.weight).toBe(sent);
      expect(resent).not.toHaveProperty("keep_weight");
    },
  );

  it("sends no weight or pool size for a new provider", async () => {
    renderCreateDialog();

    expect(screen.queryByLabelText(/weight/i)).toBeNull();
    await userEvent.type(screen.getByLabelText(/API Key/i), "sk-new");
    await userEvent.type(
      await screen.findByPlaceholderText(/Select models/i),
      "gpt-4o{enter}",
    );
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Add Provider" }).disabled,
      ).toBe(false),
    );
    await userEvent.click(screen.getByRole("button", { name: "Add Provider" }));

    expect(updateMutate).toHaveBeenCalledTimes(1);
    expect(updateMutate.mock.calls[0][0].config).not.toHaveProperty("weight");
    expect(updateMutate.mock.calls[0][0].config).not.toHaveProperty(
      "keep_weight",
    );
    expect(updateMutate.mock.calls[0][0].config).not.toHaveProperty(
      "conn_pool_size",
    );
    expect(updateMutate.mock.calls[0][0].config).not.toHaveProperty(
      "keep_conn_pool_size",
    );
  });

  const saveEditedProvider = async () => {
    renderEditDialog({ default_timeout: 30, models: ["gpt-4o"] });
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));
    const [, callbacks] = updateMutate.mock.calls[0];
    await act(async () => callbacks.onSuccess?.({}));
  };

  it("reports a clean save as a success", async () => {
    refreshState.failed = false;

    await saveEditedProvider();

    expect(snackbars).toEqual([
      { message: 'Provider "openai" updated', options: { variant: "success" } },
    ]);
  });

  it("names the half that failed when only the config re-read failed", async () => {
    // The POST landed; the follow-up read did not. Reporting this as a failed
    // save is what made users distrust the screen.
    refreshState.failed = true;

    await saveEditedProvider();

    expect(snackbars).toHaveLength(1);
    expect(snackbars[0].options.variant).toBe("warning");
    expect(snackbars[0].message).toBe(
      'Provider "openai" updated, but the provider list could not be reloaded — refresh the page to see it.',
    );
  });

  it("shows the server's reason when the save itself fails", async () => {
    renderEditDialog({ default_timeout: 30, models: ["gpt-4o"] });
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));
    const [, callbacks] = updateMutate.mock.calls[0];

    await act(async () =>
      callbacks.onError?.({ statusCode: 400, result: "Unknown provider name" }),
    );

    expect(snackbars).toEqual([
      { message: "Unknown provider name", options: { variant: "error" } },
    ]);
  });

  it("blocks Save, and says why, when no model is selected", async () => {
    renderEditDialog({ default_timeout: 30, models: [] });

    // The button is held, and the requirement stated under the field.
    expect(screen.getByRole("button", { name: "Save Changes" }).disabled).toBe(
      true,
    );
    expect(
      screen.getAllByText(/Select at least one model to enable Save/).length,
    ).toBeGreaterThan(0);
    expect(updateMutate).not.toHaveBeenCalled();
  });

  it("reports a malformed timeout with the offending value", async () => {
    renderEditDialog({ default_timeout: 30, models: ["gpt-4o"] });

    const timeout = screen.getByLabelText("Timeout");
    await userEvent.clear(timeout);
    await userEvent.type(timeout, "soon");
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    expect(updateMutate).not.toHaveBeenCalled();
    expect(
      screen.getAllByText(/whole number of seconds.*got "soon"/).length,
    ).toBeGreaterThan(0);
  });

  it("counts multiple problems in the summary", async () => {
    // Problems the button does not gate still reach the summary on click.
    renderEditDialog({ default_timeout: 30, models: ["gpt-4o"] });

    const baseUrl = screen.getByLabelText("Base URL");
    await userEvent.clear(baseUrl);
    await userEvent.type(baseUrl, "ftp://nope");
    const timeout = screen.getByLabelText("Timeout");
    await userEvent.clear(timeout);
    await userEvent.type(timeout, "soon");
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    expect(updateMutate).not.toHaveBeenCalled();
    expect(await screen.findByText("Fix 2 issues before saving")).toBeTruthy();
  });

  it("asks for the key again before moving a provider to a new base URL", async () => {
    // The stored key only goes to the URL it was saved for.
    renderEditDialog({
      base_url: "https://api.openai.com/v1",
      default_timeout: 30,
      models: ["gpt-4o"],
    });
    fireEvent.change(screen.getByLabelText(/^Base URL/), {
      target: { value: "https://proxy.example.test/v1" },
    });
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    expect(updateMutate).not.toHaveBeenCalled();
    expect(
      screen.getAllByText(/Re-enter the API key/).length,
    ).toBeGreaterThan(0);

    fireEvent.change(screen.getByLabelText(/^API Key/), {
      target: { value: "sk-synthetic-moved" },
    });
    await waitFor(
      () =>
        expect(
          screen.getByRole("button", { name: "Save Changes" }).disabled,
        ).toBe(false),
      { timeout: 3000 },
    );
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    expect(updateMutate).toHaveBeenCalledTimes(1);
    expect(updateMutate.mock.calls[0][0].config).toMatchObject({
      base_url: "https://proxy.example.test/v1",
      api_key: "sk-synthetic-moved",
    });
  });

  it("keeps the stored key when the base URL differs only by case or a trailing slash", async () => {
    renderEditDialog({
      base_url: "https://api.openai.com/v1",
      default_timeout: 30,
      models: ["gpt-4o"],
    });
    fireEvent.change(screen.getByLabelText(/^Base URL/), {
      target: { value: "HTTPS://API.OpenAI.com/v1/" },
    });
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    expect(updateMutate).toHaveBeenCalledTimes(1);
    expect(updateMutate.mock.calls[0][0].config).not.toHaveProperty("api_key");
  });

  it("asks for the key again before moving a provider to a new path prefix", async () => {
    // The gateway calls base URL + prefix + path, so a new prefix is a new
    // address for the stored key.
    renderEditDialog({
      base_url: "https://api.openai.com",
      api_format: "openai",
      api_path_prefix: "/v1",
      default_timeout: 30,
      models: ["gpt-4o"],
    });
    fireEvent.change(screen.getByLabelText("API Path Prefix"), {
      target: { value: "/openai/v1" },
    });
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    expect(updateMutate).not.toHaveBeenCalled();
    expect(
      screen.getAllByText(/Re-enter the API key/).length,
    ).toBeGreaterThan(0);

    fireEvent.change(screen.getByLabelText(/^API Key/), {
      target: { value: "sk-synthetic-moved" },
    });
    await waitFor(
      () =>
        expect(
          screen.getByRole("button", { name: "Save Changes" }).disabled,
        ).toBe(false),
      { timeout: 3000 },
    );
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    expect(updateMutate).toHaveBeenCalledTimes(1);
    expect(updateMutate.mock.calls[0][0].config).toMatchObject({
      api_path_prefix: "/openai/v1",
      api_key: "sk-synthetic-moved",
    });
  });

  it("keeps the stored key of a format that ignores a saved path prefix", async () => {
    // The gateway never applies a prefix to the anthropic format, and the
    // dialog shows no prefix field for it: Save sends the saved one back and
    // asks for no key.
    renderEditDialogFor("anthropic", {
      base_url: "https://api.anthropic.com",
      api_format: "anthropic",
      api_path_prefix: "/api",
      default_timeout: 30,
      models: ["gpt-4o"],
    });
    expect(screen.queryByLabelText("API Path Prefix")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    expect(updateMutate).toHaveBeenCalledTimes(1);
    const { config } = updateMutate.mock.calls[0][0];
    expect(config.api_path_prefix).toBe("/api");
    expect(config).not.toHaveProperty("api_key");
  });

  it("keeps the stored key when the path prefix differs only by slashes", async () => {
    // A provider saved before the field existed reads back as the default.
    renderEditDialog({
      base_url: "https://api.openai.com",
      api_format: "openai",
      default_timeout: 30,
      models: ["gpt-4o"],
    });
    fireEvent.change(screen.getByLabelText("API Path Prefix"), {
      target: { value: "v1/" },
    });
    // The same address, so the stored key lists it again before Save opens.
    await waitFor(() => expect(fetchMutate).toHaveBeenCalledTimes(2), {
      timeout: 3000,
    });
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Save Changes" }).disabled,
      ).toBe(false),
    );
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    expect(updateMutate).toHaveBeenCalledTimes(1);
    expect(updateMutate.mock.calls[0][0].config).not.toHaveProperty("api_key");
  });

  it("holds Save while the provider's models are still loading", () => {
    // Saving mid-fetch validates against an empty model list and rejects a
    // valid API key, so the action stays disabled until the request settles.
    fetchState.isPending = true;
    renderEditDialog({ default_timeout: 30, models: ["gpt-4o"] });

    const save = screen.getByRole("button", { name: "Loading models..." });
    expect(save.disabled).toBe(true);
    expect(updateMutate).not.toHaveBeenCalled();
  });

  it("can save a manually entered model while discovery is pending", async () => {
    // A hand-typed model needs no listing, so a slow lookup must not hold it.
    fetchState.isPending = true;
    fetchMutate.mockImplementation(() => {});
    renderEditDialog({
      base_url: "https://api.openai.com/v1",
      models: ["gpt-4o"],
    });

    const loading = screen.getByRole("button", { name: "Loading models..." });
    expect(loading.disabled).toBe(true);

    const input = screen.getByPlaceholderText("Fetching models...");
    await userEvent.type(input, "custom-model{enter}");
    const save = screen.getByRole("button", { name: "Save Changes" });
    expect(save.disabled).toBe(false);
    await userEvent.click(save);
    expect(updateMutate).toHaveBeenCalledTimes(1);
    expect(updateMutate.mock.calls[0][0].config.models).toEqual([
      "gpt-4o",
      "custom-model",
    ]);
  });

  it("adds a provider with a typed key and a manual model while the lookup is pending", async () => {
    // The typed key goes out with the save; only its listing is not waited on.
    fetchState.isPending = true;
    fetchMutate.mockImplementation(() => {});
    renderCreateDialog();

    await userEvent.type(screen.getByLabelText(/API Key/i), "sk-slow");
    expect(
      screen.getByRole("button", { name: "Loading models..." }).disabled,
    ).toBe(true);

    await userEvent.type(
      screen.getByPlaceholderText("Fetching models..."),
      "my-model{enter}",
    );
    const add = screen.getByRole("button", { name: "Add Provider" });
    expect(add.disabled).toBe(false);
    await userEvent.click(add);

    expect(updateMutate).toHaveBeenCalledTimes(1);
    expect(updateMutate.mock.calls[0][0].config).toMatchObject({
      api_key: "sk-slow",
      models: ["my-model"],
    });
  });

  it("blames the API key when the provider returns no models", async () => {
    // An empty 200 used to move nothing but the warning under Models.
    fetchMutate.mockImplementation(
      deferred((_vars, opts) =>
        opts?.onSuccess?.({
          models: [],
          error: "Failed to fetch models from provider",
        }),
      ),
    );
    renderCreateDialog();

    await userEvent.type(screen.getByLabelText(/API Key/i), "sk-bad");

    expect(
      await screen.findByText(/check that it is valid for this provider/i),
    ).toBeTruthy();
    expect(
      screen.getByText("Failed to fetch models from provider"),
    ).toBeTruthy();
    // Live feedback only — the summary stays down until Save.
    expect(screen.queryByText("Fix this before saving")).toBeNull();
    expect(screen.getByRole("button", { name: "Add Provider" }).disabled).toBe(
      true,
    );
  });

  it.each([
    [
      "comes back empty",
      (opts) =>
        opts?.onSuccess?.({
          models: [],
          error: "Failed to fetch models from provider",
        }),
      "Failed to fetch models from provider",
    ],
    [
      "is rejected by the provider",
      (opts) =>
        opts?.onError?.({
          code: "provider_auth_rejected",
          message: "Provider denied model lookup.",
        }),
      "Provider denied model lookup.",
    ],
  ])(
    "blocks Save when the stored key's lookup %s",
    async (_, answer, reason) => {
      // Models already saved, so that gate passes — but the key on file no
      // longer works, and saving would just keep it.
      fetchMutate.mockImplementation(deferred((_vars, opts) => answer(opts)));
      // A typed key is only listed against a stated base URL.
      renderEditDialog({
        base_url: "https://api.openai.com/v1",
        default_timeout: 30,
        models: ["gpt-3.5-turbo-0125", "gpt-3.5-turbo-1106"],
      });

      expect(await screen.findByText(reason)).toBeTruthy();
      expect(
        screen.getByRole("button", { name: "Save Changes" }).disabled,
      ).toBe(true);
      expect(
        screen.getByText(/Enter a new API key, or add model IDs manually/i),
      ).toBeTruthy();

      // A replacement key is the way out, but it has to prove itself.
      await userEvent.type(screen.getByLabelText(/API Key/i), "sk-still-bad");
      await waitFor(() => expect(fetchMutate).toHaveBeenCalledTimes(2));

      expect(
        await screen.findByText(/check that it is valid for this provider/i),
      ).toBeTruthy();
      expect(
        screen.getByRole("button", { name: "Save Changes" }).disabled,
      ).toBe(true);
      expect(updateMutate).not.toHaveBeenCalled();
    },
  );

  it("re-verifies a key typed in edit mode before allowing a save", async () => {
    // Edit mode skipped the auto-fetch, so a key typed here went unchecked.
    fetchMutate.mockImplementation(
      deferred((vars, opts) =>
        vars?.providerName
          ? opts?.onSuccess?.({
              models: [],
              error: "Failed to fetch models from provider",
            })
          : opts?.onSuccess?.({ models: ["gpt-4o", "gpt-4o-mini"] }),
      ),
    );
    renderEditDialog({
      base_url: "https://api.openai.com/v1",
      default_timeout: 30,
      models: ["gpt-3.5-turbo-0125"],
    });

    const save = await screen.findByRole("button", { name: "Save Changes" });
    expect(save.disabled).toBe(true);

    await userEvent.type(screen.getByLabelText(/API Key/i), "sk-good");

    // The refetch goes out with the typed credential, not the provider name.
    await waitFor(() => expect(fetchMutate).toHaveBeenCalledTimes(2));
    expect(fetchMutate.mock.calls[1][0]).toEqual({
      baseUrl: "https://api.openai.com/v1",
      apiKey: "sk-good",
      apiFormat: "openai",
      apiPathPrefix: "/v1",
    });

    // Only once it lists models does Save open up.
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Save Changes" }).disabled,
      ).toBe(false),
    );

    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));
    expect(updateMutate).toHaveBeenCalledTimes(1);
    expect(updateMutate.mock.calls[0][0].config.api_key).toBe("sk-good");
  });
  it("lets a hand-typed model ID unblock a provider the gateway cannot list", async () => {
    // The message says to add model IDs by hand, so that has to open Save.
    fetchMutate.mockImplementation(
      deferred((_vars, opts) =>
        opts?.onSuccess?.({ models: [], error: "Provider returned no models" }),
      ),
    );
    renderCreateDialog();

    // Probed with a plain {base_url}/models, and not AWS-exempt.
    await userEvent.click(screen.getByRole("combobox", { name: /Provider/ }));
    await userEvent.click(
      screen.getByRole("option", { name: "Custom / Self-hosted" }),
    );
    await userEvent.type(
      screen.getByLabelText(/Base URL/),
      "https://mine.example.com",
    );
    await userEvent.type(screen.getByLabelText(/API Key/i), "sk-unlistable");
    await screen.findByText(/check that it is valid for this provider/i);
    expect(screen.getByRole("button", { name: "Add Provider" }).disabled).toBe(
      true,
    );

    await userEvent.type(
      screen.getByPlaceholderText(/type manually/i),
      "my-model{enter}",
    );

    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Add Provider" }).disabled,
      ).toBe(false),
    );
    await userEvent.click(screen.getByRole("button", { name: "Add Provider" }));
    expect(updateMutate.mock.calls[0][0].config.models).toEqual(["my-model"]);
  });

  it("does not blame the stored key when the fetch itself fails", async () => {
    // No verdict was reached, so it must not block an unrelated edit.
    fetchMutate.mockImplementation(
      deferred((_vars, opts) =>
        opts?.onError?.(new Error("The request timed out. Please try again.")),
      ),
    );
    renderEditDialog({ default_timeout: 30, models: ["gpt-4o"] });

    const save = await screen.findByRole("button", { name: "Save Changes" });
    expect(save.disabled).toBe(false);
    expect(
      screen.queryByText(/Enter a new API key, or add model IDs manually/i),
    ).toBeNull();
    // The reason still surfaces, just not against the key.
    expect(
      screen.getByText("The request timed out. Please try again."),
    ).toBeTruthy();

    await userEvent.click(save);
    expect(updateMutate).toHaveBeenCalledTimes(1);
  });

  it("does not blame a typed key when the lookup times out", async () => {
    // A timeout is no verdict on the key; only a rejection may hold Save.
    const timedOut =
      "Model lookup timed out. Check the provider's base URL and try " +
      "again, or enter model IDs manually.";
    fetchMutate.mockImplementation(
      deferred((vars, opts) =>
        vars?.providerName
          ? opts?.onSuccess?.({ models: ["gpt-4o", "gpt-4o-mini"] })
          : opts?.onError?.({ code: "provider_timeout", message: timedOut }),
      ),
    );
    renderEditDialog({
      base_url: "https://api.openai.com/v1",
      default_timeout: 30,
      models: ["gpt-4o"],
    });

    await userEvent.type(screen.getByLabelText(/API Key/i), "sk-new");
    await waitFor(() => expect(fetchMutate).toHaveBeenCalledTimes(2));

    // The reason shows under Models, not against the key.
    expect(await screen.findByText(timedOut)).toBeTruthy();
    expect(
      screen.queryByText(/check that it is valid for this provider/i),
    ).toBeNull();
    const save = screen.getByRole("button", { name: "Save Changes" });
    expect(save.disabled).toBe(false);
    await userEvent.click(save);
    expect(updateMutate).toHaveBeenCalledTimes(1);
    expect(updateMutate.mock.calls[0][0].config.api_key).toBe("sk-new");
  });

  it("restores the stored key's verdict when a typed key is cleared", async () => {
    // The typed key's empty listing used to stay behind as the stored key's.
    fetchMutate.mockImplementation(
      deferred((vars, opts) =>
        vars?.providerName
          ? opts?.onSuccess?.({ models: ["gpt-4o", "gpt-4o-mini"] })
          : opts?.onSuccess?.({
              models: [],
              error: "Failed to fetch models from provider",
            }),
      ),
    );
    renderEditDialog({
      base_url: "https://api.openai.com/v1",
      default_timeout: 30,
      models: ["gpt-4o"],
    });

    const key = screen.getByLabelText(/API Key/i);
    await userEvent.type(key, "sk-bad");
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Save Changes" }).disabled,
      ).toBe(true),
    );

    await userEvent.clear(key);

    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Save Changes" }).disabled,
      ).toBe(false),
    );
    expect(
      screen.queryByText(/Enter a new API key, or add model IDs manually/i),
    ).toBeNull();
  });

  it("keeps the field errors when the summary is dismissed", async () => {
    renderEditDialog({ default_timeout: 30, models: ["gpt-4o"] });

    const timeout = screen.getByLabelText("Timeout");
    await userEvent.clear(timeout);
    await userEvent.type(timeout, "soon");
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));
    expect(await screen.findByText("Fix this before saving")).toBeTruthy();

    await userEvent.click(screen.getByRole("button", { name: /close/i }));

    // The banner goes; the marker on the field that caused it stays.
    expect(screen.queryByText("Fix this before saving")).toBeNull();
    expect(
      screen.getAllByText(/whole number of seconds.*got "soon"/).length,
    ).toBeGreaterThan(0);
  });

  it("ignores a fetch that lands after the key field was cleared", async () => {
    // The typed key's response used to arrive after the restore and overwrite
    // it, leaving a rejection message under an empty field with no way out.
    const pending = [];
    fetchMutate.mockImplementation(
      deferred((vars, opts) => {
        if (vars?.providerName) {
          opts?.onSuccess?.({ models: ["gpt-4o", "gpt-4o-mini"] });
          return;
        }
        pending.push(opts);
      }),
    );
    renderEditDialog({
      base_url: "https://api.openai.com/v1",
      default_timeout: 30,
      models: ["gpt-4o"],
    });

    const key = screen.getByLabelText(/API Key/i);
    await userEvent.type(key, "sk-slow");
    await waitFor(() => expect(pending.length).toBe(1));
    await userEvent.clear(key);
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Save Changes" }).disabled,
      ).toBe(false),
    );

    // The abandoned request finally answers.
    pending[0].onSuccess({
      models: [],
      error: "Failed to fetch models from provider",
    });

    expect(screen.getByRole("button", { name: "Save Changes" }).disabled).toBe(
      false,
    );
    expect(
      screen.queryByText(/check that it is valid for this provider/i),
    ).toBeNull();
  });

  it("ignores a lookup that lands after the form was reset", async () => {
    // Cancel, or a save made mid-lookup, resets the form. The request still
    // in flight must not then blame a key nobody typed in the new one.
    const pending = [];
    fetchMutate.mockImplementation((_vars, opts) => pending.push(opts));
    renderCreateDialog();

    await userEvent.type(screen.getByLabelText(/API Key/i), "sk-slow");
    await waitFor(() => expect(pending.length).toBe(1));
    const cancel = screen.getByRole("button", { name: "Cancel" });
    await userEvent.click(cancel);
    expect(screen.getByLabelText(/API Key/i).value).toBe("");

    // The abandoned request finally answers.
    await act(async () =>
      pending[0].onError({
        code: "provider_auth_rejected",
        message: "Provider denied model lookup.",
      }),
    );

    expect(screen.queryByText("Provider denied model lookup.")).toBeNull();
    expect(
      screen.queryByText(/check that it is valid for this provider/i),
    ).toBeNull();
  });

  it("re-arms the gate when the hand-entered model is removed", async () => {
    // The override has to follow the chips: a scratch ID typed and then deleted
    // must not leave the block lifted for a key the provider went on to reject.
    let reject = false;
    fetchMutate.mockImplementation(
      deferred((_vars, opts) =>
        opts?.onSuccess?.(
          reject
            ? { models: [], error: "Failed to fetch models from provider" }
            : { models: ["gpt-4o", "gpt-4o-mini"] },
        ),
      ),
    );
    renderCreateDialog();

    await userEvent.type(screen.getByLabelText(/API Key/i), "sk-good");
    const input = await screen.findByPlaceholderText(/Select models/i);

    await userEvent.type(input, "scratch-id{enter}");
    await userEvent.type(input, "{backspace}");
    await userEvent.type(input, "gpt-4o{enter}");
    expect(screen.queryByText("scratch-id")).toBeNull();
    expect(screen.getAllByText("gpt-4o").length).toBeGreaterThan(0);

    reject = true;
    await userEvent.clear(screen.getByLabelText(/API Key/i));
    await userEvent.type(screen.getByLabelText(/API Key/i), "sk-rejected");

    // Only a listed model is selected now, so the rejected key still blocks.
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Add Provider" }).disabled,
      ).toBe(true),
    );
    expect(updateMutate).not.toHaveBeenCalled();
  });

  it("takes pasted model IDs as a manual list", async () => {
    fetchMutate.mockImplementation(
      deferred((_vars, opts) =>
        opts?.onSuccess?.({ models: [], error: "Provider returned no models" }),
      ),
    );
    renderCreateDialog();

    await userEvent.type(screen.getByLabelText(/API Key/i), "sk-unlistable");
    await screen.findByText(/check that it is valid for this provider/i);

    const input = screen.getByPlaceholderText(/type manually/i);
    await userEvent.click(input);
    await userEvent.paste("model-a, model-b");

    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Add Provider" }).disabled,
      ).toBe(false),
    );
    await userEvent.click(screen.getByRole("button", { name: "Add Provider" }));
    expect(updateMutate.mock.calls[0][0].config.models).toEqual([
      "model-a",
      "model-b",
    ]);
  });

  it("keeps the stored listing when the dialog opens in edit mode", async () => {
    // The by-name fetch is in flight while the mount effects settle, and the
    // blank key field must not cancel it.
    renderEditDialog({ default_timeout: 30, models: ["gpt-4o"] });

    expect(await screen.findByText("(2 available)")).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));
    expect(updateMutate).toHaveBeenCalledTimes(1);
  });

  it("keeps Bedrock editable although it lists no models", async () => {
    // No list endpoint and no API Key field to explain a block on.
    fetchMutate.mockImplementation(
      deferred((_vars, opts) => opts?.onSuccess?.({ models: [] })),
    );
    renderEditDialogFor("bedrock", {
      api_format: "anthropic",
      default_timeout: 30,
      models: ["anthropic.claude-v2"],
    });

    const save = await screen.findByRole("button", { name: "Save Changes" });
    expect(save.disabled).toBe(false);
  });

  it("asks for the AWS keys again before moving Bedrock to another region", async () => {
    renderEditDialogFor("bedrock", {
      base_url: "https://bedrock-runtime.us-east-1.amazonaws.com",
      api_format: "anthropic",
      default_timeout: 30,
      models: ["anthropic.claude-v2"],
    });
    await userEvent.click(
      screen.getByRole("combobox", { name: /^AWS Region/ }),
    );
    await userEvent.click(screen.getByRole("option", { name: /eu-west-1/ }));
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    expect(updateMutate).not.toHaveBeenCalled();
    expect(
      screen.getAllByText(/Re-enter the AWS keys/).length,
    ).toBeGreaterThan(0);

    fireEvent.change(screen.getByLabelText(/^AWS Access Key ID/), {
      target: { value: "synthetic-access-id" },
    });
    fireEvent.change(screen.getByLabelText(/^AWS Secret Access Key/), {
      target: { value: "synthetic-secret" },
    });
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    expect(updateMutate).toHaveBeenCalledTimes(1);
    expect(updateMutate.mock.calls[0][0].config).toMatchObject({
      base_url: "https://bedrock-runtime.eu-west-1.amazonaws.com",
      aws_access_key_id: "synthetic-access-id",
      aws_secret_access_key: "synthetic-secret",
      aws_region: "eu-west-1",
    });
  });

  it("keeps a saved Bedrock region when only the models change", async () => {
    fetchMutate.mockImplementation(
      deferred((_vars, opts) => opts?.onSuccess?.({ models: [] })),
    );
    renderEditDialogFor("bedrock", {
      base_url: "https://bedrock-runtime.eu-west-1.amazonaws.com",
      api_format: "bedrock",
      default_timeout: 30,
      models: ["model-a"],
    });

    expect(
      screen.getByRole("combobox", { name: /^AWS Region/ }).textContent,
    ).toContain("eu-west-1");
    await userEvent.type(
      screen.getByPlaceholderText(/model IDs/i),
      "model-b{enter}",
    );
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    expect(updateMutate).toHaveBeenCalledTimes(1);
    const { config } = updateMutate.mock.calls[0][0];
    expect(config.models).toEqual(
      expect.arrayContaining(["model-a", "model-b"]),
    );
    expect(config.base_url).toBe(
      "https://bedrock-runtime.eu-west-1.amazonaws.com",
    );
    // No region is sent, so the saved one is kept; never the dialog's
    // initial us-east-1.
    expect(config).not.toHaveProperty("aws_region");
  });

  const renderSavedBedrock = () => {
    fetchMutate.mockImplementation(
      deferred((_vars, opts) => opts?.onSuccess?.({ models: [] })),
    );
    renderEditDialogFor("bedrock", {
      base_url: "https://bedrock-runtime.eu-west-1.amazonaws.com",
      api_format: "bedrock",
      default_timeout: 30,
      models: ["model-a"],
    });
  };

  const typeAwsField = (label, value) =>
    fireEvent.change(screen.getByLabelText(label), { target: { value } });

  it("sends a newly typed AWS key pair without the unchanged region", async () => {
    // update-provider keeps the saved region beside the new pair.
    renderSavedBedrock();
    typeAwsField(/^AWS Access Key ID/, "synthetic-access-id");
    typeAwsField(/^AWS Secret Access Key/, "synthetic-secret");
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    expect(updateMutate).toHaveBeenCalledTimes(1);
    const { config } = updateMutate.mock.calls[0][0];
    expect(config).toMatchObject({
      aws_access_key_id: "synthetic-access-id",
      aws_secret_access_key: "synthetic-secret",
    });
    expect(config).not.toHaveProperty("aws_region");
  });

  it("asks for the secret when a new AWS access key ID is typed", async () => {
    // A new access key ID never pairs with the saved secret.
    renderSavedBedrock();
    typeAwsField(/^AWS Access Key ID/, "synthetic-access-id");
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    expect(updateMutate).not.toHaveBeenCalled();
    expect(
      screen.getAllByText(/A new access key ID needs its secret access key/)
        .length,
    ).toBeGreaterThan(0);
  });

  it.each([
    [/^AWS Secret Access Key/, "aws_secret_access_key"],
    [/^AWS Session Token/, "aws_session_token"],
  ])(
    "sends only the AWS field typed when it is %s",
    async (label, field) => {
      // The saved access key ID (and secret) are kept beside it.
      renderSavedBedrock();
      typeAwsField(label, "synthetic-value");
      await userEvent.click(
        screen.getByRole("button", { name: "Save Changes" }),
      );

      expect(updateMutate).toHaveBeenCalledTimes(1);
      const { config } = updateMutate.mock.calls[0][0];
      expect(config[field]).toBe("synthetic-value");
      for (const other of [
        "aws_access_key_id",
        "aws_secret_access_key",
        "aws_session_token",
        "aws_region",
      ]) {
        if (other !== field) expect(config).not.toHaveProperty(other);
      }
    },
  );

  it("asks for the service-account JSON again before moving Vertex", async () => {
    renderEditDialogFor("vertex", {
      base_url:
        "https://us-central1-aiplatform.googleapis.com/v1beta1/" +
        "projects/demo-project/locations/us-central1",
      api_format: "gemini",
      default_timeout: 30,
      models: ["vertex_ai/gemini-3.7-flash"],
    });
    fireEvent.change(screen.getByLabelText(/^Vertex AI location/), {
      target: { value: "europe-west4" },
    });
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    expect(updateMutate).not.toHaveBeenCalled();
    expect(
      screen.getAllByText(/Paste the service-account JSON again/).length,
    ).toBeGreaterThan(0);

    fireEvent.change(screen.getByLabelText(/^Service-account JSON/), {
      target: {
        value: JSON.stringify({
          type: "service_account",
          project_id: "demo-project",
          client_email: "demo@example.iam.gserviceaccount.com",
          private_key: "test-key",
          token_uri: "https://oauth2.googleapis.com/token",
        }),
      },
    });
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    expect(updateMutate).toHaveBeenCalledTimes(1);
    const { config } = updateMutate.mock.calls[0][0];
    expect(config.gcp_location).toBe("europe-west4");
    expect(config.service_account_json).toContain('"type":"service_account"');
  });

  it.each(["Add", "Edit"])(
    "%s commits typed text on blur instead of a hovered model",
    async (mode) => {
      if (mode === "Add") {
        renderCreateDialog();
        await userEvent.type(screen.getByLabelText(/API Key/i), "sk-good");
      } else {
        renderEditDialog({ models: ["gpt-4o-mini"] });
      }
      const input = await screen.findByPlaceholderText(/Select models/i);
      await userEvent.type(input, "gpt");
      await userEvent.hover(screen.getByRole("option", { name: "gpt-4o" }));
      await userEvent.click(screen.getByLabelText(/Timeout/));

      expect(input).toHaveValue("");
      expect(screen.getByText("gpt")).toBeTruthy();
      expect(screen.queryByText("gpt-4o")).toBeNull();
      await userEvent.click(
        screen.getByRole("button", {
          name: mode === "Add" ? "Add Provider" : "Save Changes",
        }),
      );
      expect(updateMutate.mock.calls[0][0].config.models).toEqual(
        mode === "Add" ? ["gpt"] : ["gpt-4o-mini", "gpt"],
      );
    },
  );

  it("keeps an already-selected model when hovered before blur", async () => {
    renderEditDialog({ models: ["gpt-4o", "gpt-4o-mini"] });
    const input = await screen.findByPlaceholderText(/Select models/i);
    await userEvent.click(input);
    await userEvent.hover(screen.getByRole("option", { name: "gpt-4o" }));
    await userEvent.click(screen.getByLabelText(/Timeout/));
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));
    expect(updateMutate.mock.calls[0][0].config.models).toEqual([
      "gpt-4o",
      "gpt-4o-mini",
    ]);
  });

  it("trims typed model IDs and does not duplicate a selected model on blur", async () => {
    renderEditDialog({ models: ["gpt-4o"] });
    const input = await screen.findByPlaceholderText(/Select models/i);
    await userEvent.type(input, "  local-model  ");
    await userEvent.click(screen.getByLabelText(/Timeout/));
    await userEvent.type(input, "gpt-4o");
    await userEvent.click(screen.getByLabelText(/Timeout/));
    await userEvent.type(input, "   ");
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));
    expect(input).toHaveValue("");
    expect(updateMutate.mock.calls[0][0].config.models).toEqual([
      "gpt-4o",
      "local-model",
    ]);
  });

  it("includes a typed custom model when clicking Save directly", async () => {
    renderEditDialog({ models: ["gpt-4o"] });
    const input = await screen.findByPlaceholderText(/Select models/i);
    await userEvent.type(input, "local-model");
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));
    expect(updateMutate.mock.calls[0][0].config.models).toEqual([
      "gpt-4o",
      "local-model",
    ]);
  });

  it("does not select a merely-hovered option when the field loses focus", async () => {
    // `autoSelect` resolves blur against whichever option the mouse last
    // passed over, not what was checked — so scrolling/hovering past a third
    // row before tabbing away silently added it as a pick nobody clicked.
    fetchMutate.mockImplementation(
      deferred((_vars, opts) =>
        opts?.onSuccess?.({
          models: ["gpt-4o", "gpt-4o-mini", "gpt-4-turbo"],
        }),
      ),
    );
    renderCreateDialog();
    await userEvent.type(screen.getByLabelText(/API Key/i), "sk-good");

    const input = await screen.findByPlaceholderText(/Select models/i);
    await userEvent.click(input);
    await userEvent.click(screen.getByRole("option", { name: "gpt-4o" }));
    await userEvent.click(screen.getByRole("option", { name: "gpt-4o-mini" }));

    // Hover the third, unclicked option, then move focus elsewhere without
    // clicking it.
    await userEvent.hover(screen.getByRole("option", { name: "gpt-4-turbo" }));
    await userEvent.click(screen.getByLabelText(/Timeout/));

    expect(screen.getAllByText("gpt-4o").length).toBeGreaterThan(0);
    expect(screen.getAllByText("gpt-4o-mini").length).toBeGreaterThan(0);
    expect(screen.queryByText("gpt-4-turbo")).toBeNull();
  });
});

describe("getApiPathPrefix", () => {
  it("preserves an explicitly empty prefix", () => {
    expect(getApiPathPrefix({ api_path_prefix: "" })).toBe("");
  });

  it("uses the default for providers saved before the field existed", () => {
    expect(getApiPathPrefix({})).toBe(DEFAULT_API_PATH_PREFIX);
  });

  it("includes an explicit empty prefix in the saved OpenAI config", () => {
    expect(
      withApiPathPrefix(
        { base_url: "https://api.perplexity.ai" },
        "openai",
        "",
      ),
    ).toEqual({
      base_url: "https://api.perplexity.ai",
      api_path_prefix: "",
    });
  });

  it("does not add a path prefix for non-OpenAI formats", () => {
    // A non-empty prefix, so the branch has a real value to drop rather than a
    // blank that would look absent either way.
    const config = { base_url: "https://api.anthropic.com" };
    expect(withApiPathPrefix(config, "anthropic", "/v1")).toEqual(config);
    expect(withApiPathPrefix(config, "anthropic", "/v1")).not.toHaveProperty(
      "api_path_prefix",
    );
  });
});

describe("AddProviderDialog model discovery", () => {
  beforeEach(() => {
    updateMutate.mockReset();
    fetchState.isPending = false;
    fetchMutate.mockReset();
    fetchMutate.mockImplementation(
      deferred((_vars, opts) => opts?.onSuccess?.({ models: ["sonar"] })),
    );
  });

  it("lists models against the stored provider's own path prefix", async () => {
    renderEditDialogFor("perplexity", {
      base_url: "https://api.perplexity.ai",
      api_format: "openai",
      api_path_prefix: "/openai/v1",
      models: ["sonar"],
    });

    await waitFor(() => expect(fetchMutate).toHaveBeenCalled());
    expect(fetchMutate.mock.calls[0][0]).toMatchObject({
      providerName: "perplexity",
      apiFormat: "openai",
      apiPathPrefix: "/openai/v1",
    });
  });

  it("does not list a new prefix with the stored key, only with a typed one", async () => {
    // The stored key is only listed at the prefix it was saved with.
    renderEditDialogFor("perplexity", {
      base_url: "https://api.perplexity.ai",
      api_format: "openai",
      api_path_prefix: "/v1",
      models: ["sonar"],
    });
    await waitFor(() => expect(fetchMutate).toHaveBeenCalledTimes(1));

    const prefix = screen.getByLabelText("API Path Prefix");
    await userEvent.clear(prefix);
    await new Promise((r) => setTimeout(r, 900));
    expect(fetchMutate).toHaveBeenCalledTimes(1);

    fireEvent.change(screen.getByLabelText(/^API Key/), {
      target: { value: "sk-synthetic-typed" },
    });
    await waitFor(() => expect(fetchMutate).toHaveBeenCalledTimes(2), {
      timeout: 3000,
    });
    const typed = fetchMutate.mock.calls[1][0];
    expect(typed).toMatchObject({
      apiKey: "sk-synthetic-typed",
      apiPathPrefix: "",
    });
    expect(typed.providerName).toBeUndefined();
  });

  it("lists again with the stored key when the prefix differs only by slashes", async () => {
    // The debounced key effect returns early on a blank key in edit mode, so
    // without its own effect this change would never reach the provider.
    renderEditDialogFor("perplexity", {
      base_url: "https://api.perplexity.ai",
      api_format: "openai",
      api_path_prefix: "/v1",
      models: ["sonar"],
    });
    await waitFor(() => expect(fetchMutate).toHaveBeenCalledTimes(1));

    fireEvent.change(screen.getByLabelText("API Path Prefix"), {
      target: { value: "v1/" },
    });

    await waitFor(() => expect(fetchMutate).toHaveBeenCalledTimes(2), {
      timeout: 3000,
    });
    expect(fetchMutate.mock.calls[1][0]).toMatchObject({
      providerName: "perplexity",
      apiPathPrefix: "v1/",
    });
    // A blank key still means "keep the stored one", so none is sent.
    expect(fetchMutate.mock.calls[1][0].apiKey).toBeUndefined();
  });

  it("holds Save through the prefix refetch debounce, then saves the new prefix", async () => {
    // Save used to stay enabled through the debounce and disable only when the
    // refetch went out, so a click begun in the debounce could land on a
    // disabled button and the edit was never sent.
    let answerRefetch = null;
    fetchMutate.mockImplementation((vars, opts) => {
      // Pending from the call to the answer, as the real mutation is.
      fetchState.isPending = true;
      const answer = () => {
        fetchState.isPending = false;
        opts?.onSuccess?.({
          models:
            vars?.apiPathPrefix === "v1/" ? ["sonar", "sonar-pro"] : ["sonar"],
        });
      };
      // The refetch is answered only when the test says, so the hold can be
      // seen passing from the debounce to the request.
      if (vars?.apiPathPrefix === "v1/") answerRefetch = answer;
      else setTimeout(answer, 0);
    });
    renderEditDialogFor("perplexity", {
      base_url: "https://api.perplexity.ai",
      api_format: "openai",
      api_path_prefix: "/v1",
      models: ["sonar"],
    });
    // The stored listing has landed, so nothing is holding Save yet.
    await screen.findByText("(1 available)");
    expect(screen.getByRole("button", { name: "Save Changes" }).disabled).toBe(
      false,
    );

    // The same address spelled differently, so the stored key lists it again.
    fireEvent.change(screen.getByLabelText("API Path Prefix"), {
      target: { value: "v1/" },
    });

    // Still inside the debounce: held, saying why, and a click goes nowhere.
    const held = screen.getByRole("button", { name: "Loading models..." });
    expect(held.disabled).toBe(true);
    fireEvent.click(held);
    expect(updateMutate).not.toHaveBeenCalled();
    expect(fetchMutate).toHaveBeenCalledTimes(1);

    // A base URL edit that keeps the address reruns the key effect, which
    // drops the hold on a blank key; the refetch is still due, so it is held.
    fireEvent.change(screen.getByLabelText(/^Base URL/), {
      target: { value: "https://api.perplexity.ai/" },
    });
    expect(
      screen.getByRole("button", { name: "Loading models..." }).disabled,
    ).toBe(true);
    expect(fetchMutate).toHaveBeenCalledTimes(1);

    // Past the debounce the refetch is out with the new prefix and the stored
    // key, and Save stays held until it answers.
    await act(() => new Promise((resolve) => setTimeout(resolve, 900)));
    expect(fetchMutate).toHaveBeenCalledTimes(2);
    expect(fetchMutate.mock.calls[1][0]).toMatchObject({
      providerName: "perplexity",
      apiPathPrefix: "v1/",
    });
    expect(fetchMutate.mock.calls[1][0].apiKey).toBeUndefined();
    const pending = screen.getByRole("button", { name: "Loading models..." });
    expect(pending.disabled).toBe(true);
    fireEvent.click(pending);
    expect(updateMutate).not.toHaveBeenCalled();

    await act(async () => answerRefetch());
    expect(fetchMutate).toHaveBeenCalledTimes(2);
    await screen.findByText("(2 available)");
    const save = screen.getByRole("button", { name: "Save Changes" });
    expect(save.disabled).toBe(false);

    await userEvent.click(save);
    expect(updateMutate).toHaveBeenCalledTimes(1);
    const { config } = updateMutate.mock.calls[0][0];
    expect(config.api_path_prefix).toBe("v1/");
    expect(config).not.toHaveProperty("api_key");
  });

  it("does not list with the stored key after a prefix edit and a new format", async () => {
    // A by-name fetch lists at the saved format, so it would show that
    // format's models under the new one, where the key is needed again anyway.
    renderEditDialogFor("my-proxy", {
      base_url: "https://proxy.example.test",
      api_format: "openai",
      api_path_prefix: "/v1",
      models: ["sonar"],
    });
    await waitFor(() => expect(fetchMutate).toHaveBeenCalledTimes(1));

    fireEvent.change(screen.getByLabelText("API Path Prefix"), {
      target: { value: "/v2" },
    });
    await userEvent.click(
      screen.getByRole("combobox", { name: /^API Format/ }),
    );
    await userEvent.click(screen.getByRole("option", { name: "anthropic" }));
    await act(() => new Promise((resolve) => setTimeout(resolve, 900)));

    expect(fetchMutate).toHaveBeenCalledTimes(1);
  });

  it("does not list again when the dialog merely hydrates the prefix", async () => {
    renderEditDialogFor("perplexity", {
      base_url: "https://api.perplexity.ai",
      api_format: "openai",
      api_path_prefix: "/openai/v1",
      models: ["sonar"],
    });

    await waitFor(() => expect(fetchMutate).toHaveBeenCalledTimes(1));
    await new Promise((r) => setTimeout(r, 900));
    expect(fetchMutate).toHaveBeenCalledTimes(1);
  });

  it("carries the prefix on a typed-key fetch", async () => {
    renderCreateDialog();

    const prefix = screen.getByLabelText("API Path Prefix");
    await userEvent.clear(prefix);
    await userEvent.type(prefix, "/openai/v1");
    fireEvent.change(screen.getByLabelText(/^API Key/), {
      target: { value: "sk-test" },
    });

    await waitFor(() => expect(fetchMutate).toHaveBeenCalled(), {
      timeout: 3000,
    });
    const last = fetchMutate.mock.calls[fetchMutate.mock.calls.length - 1][0];
    expect(last).toMatchObject({
      apiKey: "sk-test",
      apiFormat: "openai",
      apiPathPrefix: "/openai/v1",
    });
  });

  it("tags a catalogue model but never a hand-typed one the catalogue didn't list", async () => {
    // Perplexity's catalogue never lists `sonar`/`sonar-pro` — those are
    // typed by hand for chat completions — but it does list aggregator IDs
    // like `openai/gpt-4o`, which must still get tagged.
    fetchMutate.mockImplementation(
      deferred((_vars, opts) =>
        opts?.onSuccess?.({ models: ["openai/gpt-4o"] }),
      ),
    );
    renderEditDialogFor("perplexity", {
      base_url: "https://api.perplexity.ai",
      api_format: "openai",
      api_path_prefix: "/v1",
      models: ["sonar", "openai/gpt-4o"],
    });

    await waitFor(() => expect(fetchMutate).toHaveBeenCalled());
    await waitFor(() =>
      expect(screen.getAllByText(RESPONSES_ONLY_TAG).length).toBe(1),
    );

    const sonarChip = screen
      .getByText("sonar")
      .closest("li, [class*='MuiChip']");
    expect(sonarChip?.textContent).not.toContain(RESPONSES_ONLY_TAG);

    const catalogueChip = screen
      .getByText("openai/gpt-4o")
      .closest("li, [class*='MuiChip']");
    expect(catalogueChip?.textContent).toContain(RESPONSES_ONLY_TAG);
  });
});

describe("API format labels", () => {
  it("names System One, and its typesafe alias, for what it is", () => {
    expect(apiFormatLabel("systemone")).toBe("System One (decision models)");
    expect(apiFormatLabel("typesafe")).toBe("System One (decision models)");
  });

  it("leaves the chat formats as their IDs", () => {
    expect(apiFormatLabel("openai")).toBe("openai");
    expect(apiFormatLabel("anthropic")).toBe("anthropic");
  });

  it("passes an empty format through so the caller's placeholder shows", () => {
    expect(apiFormatLabel(undefined)).toBeUndefined();
    expect(apiFormatLabel("")).toBe("");
  });

  it("maps only the typesafe alias onto System One", () => {
    expect(normalizeApiFormat("typesafe")).toBe("systemone");
    expect(normalizeApiFormat("openai")).toBe("openai");
    expect(isSystemOneFormat("typesafe")).toBe(true);
    expect(isSystemOneFormat("systemone")).toBe(true);
    expect(isSystemOneFormat("openai")).toBe(false);
    expect(isSystemOneFormat(undefined)).toBe(false);
  });

  it("never adds a path prefix to a System One config", () => {
    // The dialect row owns the leaf path; the prefix stays the default.
    const config = { base_url: "https://api.typesafe.ai" };
    expect(withApiPathPrefix(config, "systemone", "/v1")).toEqual(config);
  });
});

describe("AddProviderDialog System One presets", () => {
  beforeEach(() => {
    updateMutate.mockReset();
    fetchState.isPending = false;
    refreshState.failed = false;
    snackbars.length = 0;
    fetchMutate.mockReset();
    // Would list chat models if anything asked; nothing should.
    fetchMutate.mockImplementation(
      deferred((_vars, opts) => opts?.onSuccess?.({ models: ["gpt-4o"] })),
    );
  });

  // Longer than the dialog's 600ms model-fetch debounce.
  const pastDebounce = () =>
    act(() => new Promise((resolve) => setTimeout(resolve, 900)));

  const pickPreset = async (label) => {
    await userEvent.click(screen.getByRole("combobox", { name: /^Provider/ }));
    await userEvent.click(screen.getByRole("option", { name: label }));
  };

  const apiFormatField = () =>
    screen.getByRole("combobox", { name: /^API Format/ });

  const chipLabels = () =>
    Array.from(document.querySelectorAll(".MuiChip-label")).map(
      (el) => el.textContent,
    );

  it.each([
    {
      label: "TypeSafe",
      name: "typesafe",
      baseUrl: "https://api.typesafe.ai",
      models: ["jev-1.13.0", "jev-latest"],
    },
    {
      label: "Perplexity Decider",
      name: "perplexity-decider",
      baseUrl: "https://api.perplexity.ai",
      models: ["pplx-decider-v1.1-27b", "pplx-decider-v1-27b"],
    },
  ])(
    "$label saves System One with its endpoint and built-in models, never probing",
    async ({ label, name, baseUrl, models }) => {
      renderCreateDialog();
      await pickPreset(label);

      expect(screen.getByLabelText(/^Base URL/).value).toBe(baseUrl);
      expect(apiFormatField().textContent).toBe("System One (decision models)");
      expect(apiFormatField().getAttribute("aria-disabled")).toBe("true");
      // System One has no path prefix to set.
      expect(screen.queryByLabelText("API Path Prefix")).toBeNull();
      // Offered and already selected: there is no listing to wait for.
      expect(chipLabels()).toEqual(models);
      expect(screen.getByText(SYSTEM_ONE_MODELS_HELP)).toBeTruthy();

      await userEvent.type(screen.getByLabelText(/^API Key/), "key-123");
      await pastDebounce();
      expect(fetchMutate).not.toHaveBeenCalled();

      await userEvent.click(
        screen.getByRole("button", { name: "Add Provider" }),
      );
      expect(fetchMutate).not.toHaveBeenCalled();
      expect(updateMutate).toHaveBeenCalledTimes(1);
      expect(updateMutate.mock.calls[0][0]).toEqual({
        gatewayId: "gw-1",
        name,
        config: {
          base_url: baseUrl,
          api_format: "systemone",
          api_key: "key-123",
          models,
          create_only: true,
        },
      });
    },
  );

  it("does not read the Perplexity Decider as Perplexity's Responses catalogue", async () => {
    // Same host as the chat API, whose catalogue is tagged Responses-only.
    renderCreateDialog();
    await pickPreset("Perplexity Decider");

    expect(screen.queryByText(RESPONSES_ONLY_TAG)).toBeNull();
    // So Select All still covers its models.
    expect(screen.getByRole("button", { name: "Deselect All" })).toBeTruthy();
  });

  it("requires a base URL for a custom System One endpoint", async () => {
    renderCreateDialog();
    await pickPreset("Custom System One endpoint");

    const baseUrl = screen.getByLabelText(/^Base URL/);
    expect(baseUrl.value).toBe("");
    expect(baseUrl.required).toBe(true);
    expect(apiFormatField().textContent).toBe("System One (decision models)");
    expect(
      screen.getByText(/the gateway posts to this URL plus \/v1\/systemone/),
    ).toBeTruthy();
    // No built-in list for an endpoint we know nothing about.
    expect(chipLabels()).toEqual([]);

    await userEvent.type(screen.getByLabelText(/^API Key/), "key-123");
    await userEvent.type(
      screen.getByPlaceholderText(/comma-separated model IDs/i),
      "strands-decider{enter}",
    );
    await userEvent.click(screen.getByRole("button", { name: "Add Provider" }));

    expect(updateMutate).not.toHaveBeenCalled();
    expect(
      screen.getAllByText(/This provider has no preset endpoint/).length,
    ).toBeGreaterThan(0);
  });

  it("rejects a custom System One base URL that is not http(s)", async () => {
    renderCreateDialog();
    await pickPreset("Custom System One endpoint");

    await userEvent.type(
      screen.getByLabelText(/^Base URL/),
      "ftp://decider.example.com",
    );
    await userEvent.type(screen.getByLabelText(/^API Key/), "key-123");
    await userEvent.type(
      screen.getByPlaceholderText(/comma-separated model IDs/i),
      "strands-decider{enter}",
    );
    await userEvent.click(screen.getByRole("button", { name: "Add Provider" }));

    expect(updateMutate).not.toHaveBeenCalled();
    expect(
      screen.getAllByText(/Base URL must start with http:\/\/ or https:\/\//)
        .length,
    ).toBeGreaterThan(0);
  });

  it.each(["", "   "])(
    "saves a keyless custom System One endpoint with clear optional-key help (key %j)",
    async (apiKey) => {
      renderCreateDialog();
      await pickPreset("Custom System One endpoint");
      fireEvent.change(screen.getByLabelText(/^Base URL/), {
        target: { value: "https://decider.example.com" },
      });
      fireEvent.change(screen.getByLabelText(/^API Key/), {
        target: { value: apiKey },
      });
      expect(screen.getByLabelText(/^API Key/).required).toBe(false);
      expect(
        screen.getByText(/Optional for a self-hosted System One endpoint/),
      ).toBeTruthy();
      await userEvent.type(
        screen.getByPlaceholderText(/comma-separated model IDs/i),
        "strands-decider{enter}",
      );
      await userEvent.click(
        screen.getByRole("button", { name: "Add Provider" }),
      );

      expect(updateMutate).toHaveBeenCalledTimes(1);
      expect(updateMutate.mock.calls[0][0]).toEqual({
        gatewayId: "gw-1",
        name: "custom-systemone",
        config: {
          base_url: "https://decider.example.com",
          api_format: "systemone",
          models: ["strands-decider"],
          create_only: true,
        },
      });
      expect(fetchMutate).not.toHaveBeenCalled();
    },
  );

  it.each([
    "",
    "https://",
    "https://bad host.invalid",
    "https://decider.example.com:invalid",
  ])("refuses a keyless endpoint with invalid Base URL %j", async (baseUrl) => {
    renderCreateDialog();
    await pickPreset("Custom System One endpoint");
    fireEvent.change(screen.getByLabelText(/^Base URL/), {
      target: { value: baseUrl },
    });
    expect(screen.getByLabelText(/^API Key/).required).toBe(true);
    await userEvent.type(
      screen.getByPlaceholderText(/comma-separated model IDs/i),
      "strands-decider{enter}",
    );
    await userEvent.click(screen.getByRole("button", { name: "Add Provider" }));
    expect(updateMutate).not.toHaveBeenCalled();
    expect(
      screen.getByLabelText(/^Base URL/).getAttribute("aria-invalid"),
    ).toBe("true");
  });

  it.each(["TypeSafe", "Perplexity Decider", "OpenAI"])(
    "still requires an API key for %s",
    async (label) => {
      renderCreateDialog();
      await pickPreset(label);
      expect(screen.getByLabelText(/^API Key/).required).toBe(true);
      if (label === "OpenAI") {
        await userEvent.type(
          screen.getByPlaceholderText(/type manually/i),
          "gpt-4o{enter}",
        );
      }
      await userEvent.click(
        screen.getByRole("button", { name: "Add Provider" }),
      );
      expect(updateMutate).not.toHaveBeenCalled();
      expect(screen.getAllByText("API key is required").length).toBeGreaterThan(
        0,
      );
    },
  );

  it.each([
    "https://API.TypeSafe.AI./v1",
    "https://api.perplexity.ai",
    "https://api.openai.com/v1",
  ])(
    "requires a key when a custom System One endpoint uses vendor URL %s",
    async (baseUrl) => {
      renderCreateDialog();
      await pickPreset("Custom System One endpoint");
      fireEvent.change(screen.getByLabelText(/^Base URL/), {
        target: { value: baseUrl },
      });
      expect(screen.getByLabelText(/^API Key/).required).toBe(true);
      expect(screen.queryByText(/Optional for a self-hosted/)).toBeNull();
      await userEvent.type(
        screen.getByPlaceholderText(/comma-separated model IDs/i),
        "strands-decider{enter}",
      );
      await userEvent.click(
        screen.getByRole("button", { name: "Add Provider" }),
      );
      expect(updateMutate).not.toHaveBeenCalled();
    },
  );

  it("resaves a keyless custom System One provider without adding a key", async () => {
    renderEditDialogFor("custom-systemone", {
      base_url: "https://decider.example.com",
      api_format: "systemone",
      models: ["strands-decider"],
    });
    expect(screen.getByText(/Optional for a self-hosted/)).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));
    expect(updateMutate.mock.calls[0][0].config).not.toHaveProperty("api_key");
    expect(fetchMutate).not.toHaveBeenCalled();
  });

  it("saves a custom System One endpoint with the URL and typed model", async () => {
    renderCreateDialog();
    await pickPreset("Custom System One endpoint");

    await userEvent.type(
      screen.getByLabelText(/^Base URL/),
      "https://decider.example.com",
    );
    await userEvent.type(screen.getByLabelText(/^API Key/), "key-123");
    await pastDebounce();
    await userEvent.type(
      screen.getByPlaceholderText(/comma-separated model IDs/i),
      "strands-decider{enter}",
    );
    await userEvent.click(screen.getByRole("button", { name: "Add Provider" }));

    expect(fetchMutate).not.toHaveBeenCalled();
    expect(updateMutate).toHaveBeenCalledTimes(1);
    expect(updateMutate.mock.calls[0][0]).toMatchObject({
      name: "custom-systemone",
      config: {
        base_url: "https://decider.example.com",
        api_format: "systemone",
        api_key: "key-123",
        models: ["strands-decider"],
      },
    });
    expect(updateMutate.mock.calls[0][0].config).not.toHaveProperty(
      "api_path_prefix",
    );
  });

  it("goes back to a chat format and an empty list when a chat preset is picked", async () => {
    renderCreateDialog();
    await pickPreset("TypeSafe");
    await pickPreset("OpenAI");

    expect(apiFormatField().textContent).toBe("openai");
    expect(chipLabels()).toEqual([]);
    expect(screen.getByLabelText(/^Base URL/).value).toBe(
      "https://api.openai.com/v1",
    );
  });

  it("does not offer System One for a chat preset", async () => {
    renderCreateDialog();
    expect(apiFormatField()).toHaveTextContent("openai");
    expect(apiFormatField()).toHaveAttribute("aria-disabled", "true");
  });

  it("opens a saved TypeSafe provider without listing models", async () => {
    renderEditDialogFor("typesafe", {
      base_url: "https://api.typesafe.ai",
      api_format: "systemone",
      models: ["jev-1.13.0"],
    });
    await pastDebounce();

    expect(fetchMutate).not.toHaveBeenCalled();
    expect(apiFormatField().textContent).toBe("System One (decision models)");
    // The other built-in model is still on offer.
    await userEvent.click(screen.getByRole("button", { name: "Select All" }));
    expect(chipLabels()).toEqual(["jev-1.13.0", "jev-latest"]);

    const save = screen.getByRole("button", { name: "Save Changes" });
    expect(save.disabled).toBe(false);
    await userEvent.click(save);
    expect(updateMutate.mock.calls[0][0].config).toEqual({
      base_url: "https://api.typesafe.ai",
      api_format: "systemone",
      models: ["jev-1.13.0", "jev-latest"],
      keep_conn_pool_size: true,
      keep_weight: true,
    });
  });

  it("saves the typesafe alias as System One", async () => {
    renderEditDialogFor("typesafe", {
      base_url: "https://api.typesafe.ai",
      api_format: "typesafe",
      models: ["jev-latest"],
    });

    expect(apiFormatField().textContent).toBe("System One (decision models)");
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));
    expect(updateMutate.mock.calls[0][0].config.api_format).toBe("systemone");
    expect(fetchMutate).not.toHaveBeenCalled();
  });

  it("repairs a decision preset that was saved with a chat format", async () => {
    // The admin API defaults api_format to openai, which would make TypeSafe a
    // chat provider; the dialog must not show it as one, or probe it.
    renderEditDialogFor("perplexity-decider", {
      base_url: "https://api.perplexity.ai",
      api_format: "openai",
      models: ["pplx-decider-v1.1-27b"],
    });

    expect(apiFormatField().textContent).toBe("System One (decision models)");
    // The key was saved for the chat format, so the repair takes it again.
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));
    expect(updateMutate).not.toHaveBeenCalled();
    expect(
      screen.getAllByText(/Re-enter the API key/).length,
    ).toBeGreaterThan(0);

    await userEvent.type(screen.getByLabelText(/^API Key/), "key-repaired");
    await pastDebounce();
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));
    expect(updateMutate.mock.calls[0][0].config).toMatchObject({
      api_format: "systemone",
      api_key: "key-repaired",
    });
    expect(fetchMutate).not.toHaveBeenCalled();
  });

  it("keeps the saved key and prefix of a System One provider saved unchanged", async () => {
    // The gateway applies the prefix to System One, but the dialog has no
    // field for it. Save sends the saved one back, so nothing moves and no
    // empty key clears the saved one.
    renderEditDialogFor("custom-systemone", {
      base_url: "https://decider.example.com",
      api_format: "systemone",
      api_path_prefix: "/api",
      models: ["strands-decider"],
    });
    expect(screen.queryByText(/A saved key is not kept/)).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    expect(updateMutate).toHaveBeenCalledTimes(1);
    expect(updateMutate.mock.calls[0][0].config).toEqual({
      base_url: "https://decider.example.com",
      api_format: "systemone",
      api_path_prefix: "/api",
      models: ["strands-decider"],
      keep_conn_pool_size: true,
      keep_weight: true,
    });
  });

  it("clears the saved key when a keyless endpoint moves without one", async () => {
    // The dialog cannot tell whether a key was saved; an empty key makes the
    // backend drop it rather than send it to the new endpoint.
    renderEditDialogFor("custom-systemone", {
      base_url: "https://decider.example.com",
      api_format: "systemone",
      models: ["strands-decider"],
    });
    fireEvent.change(screen.getByLabelText(/^Base URL/), {
      target: { value: "https://decider.next.example.com" },
    });
    expect(screen.getByText(/A saved key is not kept/)).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    expect(updateMutate).toHaveBeenCalledTimes(1);
    expect(updateMutate.mock.calls[0][0].config).toMatchObject({
      base_url: "https://decider.next.example.com",
      api_key: "",
    });
    expect(fetchMutate).not.toHaveBeenCalled();
  });

  it("never probes a saved custom System One endpoint, even with a new key", async () => {
    renderEditDialogFor("custom-systemone", {
      base_url: "https://decider.example.com",
      api_format: "systemone",
      models: ["strands-decider"],
    });

    await userEvent.type(screen.getByLabelText(/^API Key/), "key-rotated");
    await pastDebounce();

    expect(fetchMutate).not.toHaveBeenCalled();
    const save = screen.getByRole("button", { name: "Save Changes" });
    expect(save.disabled).toBe(false);
    await userEvent.click(save);
    expect(updateMutate.mock.calls[0][0].config).toMatchObject({
      api_format: "systemone",
      api_key: "key-rotated",
      models: ["strands-decider"],
    });
  });
});

describe("AddProviderDialog OpenAI decision models", () => {
  beforeEach(() => {
    updateMutate.mockReset();
    fetchState.isPending = false;
    fetchMutate.mockReset();
    fetchMutate.mockImplementation(
      deferred((_vars, opts) =>
        opts?.onSuccess?.({ models: ["gpt-4o", "gpt-4o-mini"] }),
      ),
    );
  });

  it("offers gpt-6-luna beside OpenAI's listing, tagged and out of Select All", async () => {
    renderCreateDialog();

    await userEvent.type(screen.getByLabelText(/^API Key/), "sk-good");
    const input = await screen.findByPlaceholderText(/Select models/i);
    // The count stays the listing's own.
    expect(screen.getByText("(2 available)")).toBeTruthy();

    await userEvent.click(screen.getByRole("button", { name: "Select All" }));
    expect(
      Array.from(document.querySelectorAll(".MuiChip-label")).map(
        (el) => el.textContent,
      ),
    ).toEqual(["gpt-4o", "gpt-4o-mini"]);

    await userEvent.click(input);
    const luna = await screen.findByRole("option", { name: /gpt-6-luna/ });
    expect(luna.textContent).toContain(DECISIONS_ONLY_TAG);
    expect(
      screen.getByRole("option", { name: /gpt-4o-mini/ }).textContent,
    ).not.toContain(DECISIONS_ONLY_TAG);

    await userEvent.click(luna);
    // Closed first: with autoSelect, blurring an open list toggles the
    // highlighted option again.
    await userEvent.keyboard("{Escape}");
    await userEvent.click(screen.getByRole("button", { name: "Add Provider" }));
    expect(updateMutate.mock.calls[0][0].config.models).toEqual([
      "gpt-4o",
      "gpt-4o-mini",
      "gpt-6-luna",
    ]);
  });

  it("does not let gpt-6-luna stand in for a listing that came back empty", async () => {
    fetchMutate.mockImplementation(
      deferred((_vars, opts) =>
        opts?.onSuccess?.({
          models: [],
          error: "Failed to fetch models from provider",
        }),
      ),
    );
    renderCreateDialog();

    await userEvent.type(screen.getByLabelText(/^API Key/), "sk-bad");
    await screen.findByText(/check that it is valid for this provider/i);

    await userEvent.click(screen.getByPlaceholderText(/type manually/i));
    expect(screen.queryByRole("option", { name: /gpt-6-luna/ })).toBeNull();
    expect(screen.getByRole("button", { name: "Add Provider" }).disabled).toBe(
      true,
    );
  });

  it("keeps the gate for a rejected key after gpt-6-luna was picked", async () => {
    // Picked from the list, so it is not a hand-typed override.
    let reject = false;
    fetchMutate.mockImplementation(
      deferred((_vars, opts) =>
        opts?.onSuccess?.(
          reject
            ? { models: [], error: "Failed to fetch models from provider" }
            : { models: ["gpt-4o"] },
        ),
      ),
    );
    renderCreateDialog();

    await userEvent.type(screen.getByLabelText(/^API Key/), "sk-good");
    const input = await screen.findByPlaceholderText(/Select models/i);
    await userEvent.click(input);
    await userEvent.click(
      await screen.findByRole("option", { name: /gpt-6-luna/ }),
    );
    await userEvent.keyboard("{Escape}");
    // Selected, with the tag carried into its chip.
    expect(
      Array.from(document.querySelectorAll(".MuiChip-label")).map(
        (el) => el.textContent,
      ),
    ).toEqual([`gpt-6-luna${DECISIONS_ONLY_TAG}`]);

    reject = true;
    await userEvent.clear(screen.getByLabelText(/^API Key/));
    await userEvent.type(screen.getByLabelText(/^API Key/), "sk-rejected");

    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Add Provider" }).disabled,
      ).toBe(true),
    );
    expect(updateMutate).not.toHaveBeenCalled();
  });
});

describe("AddProviderDialog provider names", () => {
  beforeEach(() => {
    updateMutate.mockReset();
    fetchState.isPending = false;
    refreshState.failed = false;
    snackbars.length = 0;
    fetchMutate.mockReset();
    fetchMutate.mockImplementation(
      deferred((_vars, opts) => opts?.onSuccess?.({ models: ["m-1"] })),
    );
  });

  const renderWithNames = (existingNames) =>
    render(
      withClient(
        <AddProviderDialog
          open
          onClose={vi.fn()}
          gatewayId="gw-1"
          existingNames={existingNames}
        />,
      ),
    );

  const addModel = async (model) => {
    await userEvent.type(
      await screen.findByPlaceholderText(/Select models|type manually/i),
      `${model}{enter}`,
    );
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Add Provider" }).disabled,
      ).toBe(false),
    );
  };

  const fillCustom = async (customName) => {
    await userEvent.click(screen.getByLabelText(/^Provider/));
    await userEvent.click(
      screen.getByRole("option", { name: "Custom / Self-hosted" }),
    );
    const nameField = screen.getByLabelText(/^Name/);
    await userEvent.clear(nameField);
    if (customName) await userEvent.type(nameField, customName);
    await userEvent.type(
      screen.getByLabelText(/Base URL/),
      "https://api.perplexity.ai",
    );
    await userEvent.type(screen.getByLabelText(/API Key/i), "pplx-test");
    await waitFor(() => expect(fetchMutate).toHaveBeenCalled());
    await addModel("sonar");
  };

  it("saves a custom provider under the name typed, next to an existing one", async () => {
    // The second Perplexity API needs its own provider; it used to replace
    // the first, because every custom provider was saved as "custom".
    renderWithNames(["custom", "openai"]);
    await fillCustom("perplexity-sonar");
    await userEvent.click(screen.getByRole("button", { name: "Add Provider" }));

    await waitFor(() => expect(updateMutate).toHaveBeenCalledTimes(1));
    expect(updateMutate.mock.calls[0][0].name).toBe("perplexity-sonar");
    expect(updateMutate.mock.calls[0][0].config.base_url).toBe(
      "https://api.perplexity.ai",
    );
  });

  it("treats an object method name as an ordinary name", async () => {
    renderWithNames([]);
    await fillCustom("constructor");
    await userEvent.click(screen.getByRole("button", { name: "Add Provider" }));

    await waitFor(() => expect(updateMutate).toHaveBeenCalledTimes(1));
    expect(updateMutate.mock.calls[0][0].name).toBe("constructor");
  });

  it("keeps the old name for a first custom provider", async () => {
    renderWithNames(["openai"]);
    await fillCustom("custom");
    await userEvent.click(screen.getByRole("button", { name: "Add Provider" }));

    await waitFor(() => expect(updateMutate).toHaveBeenCalledTimes(1));
    expect(updateMutate.mock.calls[0][0].name).toBe("custom");
  });

  it.each([
    ["custom", /A provider named "custom" already exists/],
    ["openai", /"openai" is a built-in provider/],
    ["openrouter", /"openrouter" is a built-in provider/],
    ["Perplexity Sonar", /Use lowercase letters, digits, - and _/],
    ["", /Name is required/],
  ])("refuses the name %j", async (customName, message) => {
    renderWithNames(["custom"]);
    await fillCustom(customName);
    await userEvent.click(screen.getByRole("button", { name: "Add Provider" }));

    expect((await screen.findAllByText(message)).length).toBeGreaterThan(0);
    expect(updateMutate).not.toHaveBeenCalled();
  });

  it("offers Perplexity on its Agent API endpoint", async () => {
    renderWithNames([]);
    await userEvent.click(screen.getByLabelText(/^Provider/));
    await userEvent.click(screen.getByRole("option", { name: "Perplexity" }));

    expect(screen.queryByLabelText(/^Name/)).toBeNull();
    expect(screen.getByLabelText(/Base URL/).value).toBe(
      "https://api.perplexity.ai/v1",
    );
    await userEvent.type(screen.getByLabelText(/API Key/i), "pplx-test");
    await waitFor(() => expect(fetchMutate).toHaveBeenCalled());
    await addModel("perplexity/sonar");
    await userEvent.click(screen.getByRole("button", { name: "Add Provider" }));

    await waitFor(() => expect(updateMutate).toHaveBeenCalledTimes(1));
    const payload = updateMutate.mock.calls[0][0];
    expect(payload.name).toBe("perplexity");
    expect(payload.config.base_url).toBe("https://api.perplexity.ai/v1");
    expect(payload.config.api_path_prefix).toBe("/v1");
  });

  it("offers API Route on its OpenAI-compatible endpoint with one /v1 prefix", async () => {
    renderWithNames([]);
    await userEvent.click(screen.getByLabelText(/^Provider/));
    await userEvent.click(screen.getByRole("option", { name: "API Route" }));

    expect(screen.queryByLabelText(/^Name/)).toBeNull();
    expect(screen.getByLabelText(/Base URL/).value).toBe(
      "https://global.api-route.com/v1",
    );
    expect(screen.getByLabelText(/API Path Prefix/i).value).toBe("/v1");
    await userEvent.type(screen.getByLabelText(/API Key/i), "synthetic-key");
    await waitFor(() => expect(fetchMutate).toHaveBeenCalled());
    await addModel("example-model");
    await userEvent.click(screen.getByRole("button", { name: "Add Provider" }));

    await waitFor(() => expect(updateMutate).toHaveBeenCalledTimes(1));
    const payload = updateMutate.mock.calls[0][0];
    expect(payload.name).toBe("api-route");
    expect(payload.config.api_format).toBe("openai");
    expect(payload.config.base_url).toBe("https://global.api-route.com/v1");
    expect(payload.config.api_path_prefix).toBe("/v1");
  });

  // The gateway's own presets for these, each listed and saved at the base URL
  // and path prefix the gateway calls: DeepInfra's OpenAI-compatible API is
  // under /v1/openai, and Telnyx's under /openai.
  it.each([
    ["Cerebras", "cerebras", "https://api.cerebras.ai/v1", "/v1"],
    ["DeepInfra", "deepinfra", "https://api.deepinfra.com", "/v1/openai"],
    ["Hugging Face", "huggingface", "https://router.huggingface.co/v1", "/v1"],
    ["Anyscale", "anyscale", "https://api.endpoints.anyscale.com/v1", "/v1"],
    ["xAI", "xai", "https://api.x.ai/v1", "/v1"],
    ["OpenRouter", "openrouter", "https://openrouter.ai/api/v1", "/v1"],
    ["Telnyx", "telnyx", "https://api.telnyx.com/v2/ai/openai", "/openai"],
  ])("offers %s on the gateway's preset endpoint", async (label, id, url, prefix) => {
    renderWithNames([]);
    await userEvent.click(screen.getByLabelText(/^Provider/));
    await userEvent.click(screen.getByRole("option", { name: label }));

    expect(screen.queryByLabelText(/^Name/)).toBeNull();
    expect(screen.getByLabelText(/Base URL/).value).toBe(url);
    expect(screen.getByLabelText(/API Path Prefix/i).value).toBe(prefix);
    await userEvent.type(screen.getByLabelText(/API Key/i), "synthetic-key");
    await waitFor(() => expect(fetchMutate).toHaveBeenCalled());
    // What discovery lists against, and what the gateway is saved to call.
    expect(fetchMutate.mock.calls.at(-1)[0]).toEqual({
      baseUrl: url,
      apiKey: "synthetic-key",
      apiFormat: "openai",
      apiPathPrefix: prefix,
    });
    await addModel("example-model");
    await userEvent.click(screen.getByRole("button", { name: "Add Provider" }));

    await waitFor(() => expect(updateMutate).toHaveBeenCalledTimes(1));
    const payload = updateMutate.mock.calls[0][0];
    expect(payload.name).toBe(id);
    expect(payload.config.api_format).toBe("openai");
    expect(payload.config.base_url).toBe(url);
    expect(payload.config.api_path_prefix).toBe(prefix);
  });

  // The gateway's preset IDs (KnownProviders in
  // agentcc-gateway/internal/config/provider_presets.go), stated here rather
  // than read from the menu. Replicate is left out on purpose: its API is not
  // OpenAI-compatible (see PROVIDER_PRESETS).
  const GATEWAY_PRESET_IDS = [
    "groq",
    "mistral",
    "together",
    "fireworks",
    "deepinfra",
    "perplexity",
    "cerebras",
    "xai",
    "huggingface",
    "anyscale",
    "openrouter",
    "telnyx",
    "api-route",
    "azure",
  ];

  it("offers every provider the gateway presets", async () => {
    renderWithNames([]);
    await userEvent.click(screen.getByLabelText(/^Provider/));
    const offered = screen
      .getAllByRole("option")
      .map((option) => option.getAttribute("data-value"));

    expect(offered).toEqual(
      expect.arrayContaining([...GATEWAY_PRESET_IDS, "perplexity-chat", "deepgram"]),
    );
  });

  it("submits Perplexity Sonar chat preset with empty path prefix", async () => {
    renderWithNames([]);
    await userEvent.click(screen.getByLabelText(/^Provider/));
    await userEvent.click(
      screen.getByRole("option", { name: "Perplexity Sonar (Chat)" }),
    );
    await userEvent.type(screen.getByLabelText(/API Key/i), "pplx-test-key");
    await waitFor(() => expect(fetchMutate).toHaveBeenCalled());
    await addModel("sonar");
    await userEvent.click(screen.getByRole("button", { name: "Add Provider" }));

    await waitFor(() => expect(updateMutate).toHaveBeenCalledTimes(1));
    const [payload] = updateMutate.mock.calls[0];
    expect(payload.name).toBe("perplexity-chat");
    expect(payload.config.api_format).toBe("openai");
    expect(payload.config.base_url).toBe("https://api.perplexity.ai");
    expect(payload.config.api_path_prefix).toBe("");
  });

  it("refuses to add a preset under an ID that is already a provider", async () => {
    // A custom provider may already be saved as "openrouter"; adding the
    // preset would replace it and its key.
    renderWithNames(["openrouter"]);
    await userEvent.click(screen.getByLabelText(/^Provider/));
    await userEvent.click(screen.getByRole("option", { name: "OpenRouter" }));
    await userEvent.type(screen.getByLabelText(/API Key/i), "synthetic-key");
    await waitFor(() => expect(fetchMutate).toHaveBeenCalled());
    await addModel("example-model");
    await userEvent.click(screen.getByRole("button", { name: "Add Provider" }));

    expect(
      (
        await screen.findAllByText(
          /A provider named "openrouter" already exists\. Edit that provider/,
        )
      ).length,
    ).toBeGreaterThan(0);
    expect(updateMutate).not.toHaveBeenCalled();
  });

  it("neither lists nor saves with a preset's base URL cleared", async () => {
    // A blank URL would list the typed key against a default host, not the
    // preset's provider.
    renderWithNames([]);
    await userEvent.click(screen.getByLabelText(/^Provider/));
    await userEvent.click(screen.getByRole("option", { name: "Hugging Face" }));
    fireEvent.change(screen.getByLabelText(/^API Key/), {
      target: { value: "synthetic-key" },
    });
    await waitFor(() => expect(fetchMutate).toHaveBeenCalledTimes(1), {
      timeout: 3000,
    });
    expect(fetchMutate.mock.calls[0][0].baseUrl).toBe(
      "https://router.huggingface.co/v1",
    );

    fireEvent.change(screen.getByLabelText(/^Base URL/), {
      target: { value: "" },
    });
    // Longer than the dialog's 600ms model-fetch debounce.
    await act(() => new Promise((resolve) => setTimeout(resolve, 900)));
    expect(fetchMutate).toHaveBeenCalledTimes(1);

    await addModel("example-model");
    await userEvent.click(screen.getByRole("button", { name: "Add Provider" }));
    expect(updateMutate).not.toHaveBeenCalled();
    expect(
      screen.getByLabelText(/^Base URL/).getAttribute("aria-invalid"),
    ).toBe("true");
    expect(screen.getByLabelText(/^Base URL/).required).toBe(true);
  });

  it("labels each built-in provider as the gateway pages name it", async () => {
    renderWithNames([]);
    await userEvent.click(screen.getByLabelText(/^Provider/));
    const named = screen
      .getAllByRole("option")
      .filter(
        (option) => !option.getAttribute("data-value").startsWith("custom"),
      );

    expect(named.map((option) => option.textContent)).toEqual(
      expect.arrayContaining(["Cerebras", "OpenRouter"]),
    );
    named.forEach((option) => {
      expect(
        providerDisplayName({ name: option.getAttribute("data-value") }),
      ).toBe(option.textContent);
    });
  });

  it("splits comma-separated model IDs into separate chips on Enter and blur and saves exact list with no commas", async () => {
    renderWithNames([]);
    await userEvent.click(screen.getByLabelText(/^Provider/));
    await userEvent.click(screen.getByRole("option", { name: "OpenAI" }));
    fireEvent.change(screen.getByLabelText(/^API Key/), {
      target: { value: "synthetic-key" },
    });

    const modelInput = screen.getByPlaceholderText(/model/i);
    await userEvent.type(modelInput, "gpt-5.2, gpt-5.2-mini{enter}");

    // Assert two distinct chips immediately after pressing Enter.
    expect(screen.getByText("gpt-5.2")).toBeInTheDocument();
    expect(screen.getByText("gpt-5.2-mini")).toBeInTheDocument();
    expect(screen.queryByText("gpt-5.2, gpt-5.2-mini")).toBeNull();

    await userEvent.type(modelInput, "o4-mini, gpt-4.1");
    fireEvent.blur(modelInput);

    expect(screen.getByText("o4-mini")).toBeInTheDocument();
    expect(screen.getByText("gpt-4.1")).toBeInTheDocument();
    expect(screen.queryByText("o4-mini, gpt-4.1")).toBeNull();

    await userEvent.click(screen.getByRole("button", { name: "Add Provider" }));

    expect(updateMutate).toHaveBeenCalledTimes(1);
    const savedModels = updateMutate.mock.calls[0][0].config.models;
    expect(savedModels).toEqual([
      "gpt-5.2",
      "gpt-5.2-mini",
      "o4-mini",
      "gpt-4.1",
    ]);
    expect(savedModels.every((modelId) => !modelId.includes(","))).toBe(true);
  });

  it("splits pasted comma/newline model lists into individual chips and saves exact list", async () => {
    renderWithNames([]);
    await userEvent.click(screen.getByLabelText(/^Provider/));
    await userEvent.click(screen.getByRole("option", { name: "OpenAI" }));
    fireEvent.change(screen.getByLabelText(/^API Key/), {
      target: { value: "synthetic-key" },
    });

    const modelInput = screen.getByPlaceholderText(/model/i);
    fireEvent.paste(modelInput, {
      clipboardData: {
        getData: () =>
          "openai/gpt-4o-mini, deepseek/deepseek-chat-v3.1\nanthropic/claude-3.5-sonnet",
      },
    });

    expect(screen.getByText("openai/gpt-4o-mini")).toBeInTheDocument();
    expect(screen.getByText("deepseek/deepseek-chat-v3.1")).toBeInTheDocument();
    expect(screen.getByText("anthropic/claude-3.5-sonnet")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Add Provider" }));

    expect(updateMutate).toHaveBeenCalledTimes(1);
    const savedModels = updateMutate.mock.calls[0][0].config.models;
    expect(savedModels).toEqual([
      "openai/gpt-4o-mini",
      "deepseek/deepseek-chat-v3.1",
      "anthropic/claude-3.5-sonnet",
    ]);
    expect(savedModels.every((modelId) => !modelId.includes(","))).toBe(true);
  });
});
