import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";
import axios from "src/utils/axios";

import AddProviderDialog from "./AddProviderDialog";

vi.mock("./providerDiscovery", () => ({
  PROVIDER_MODEL_DISCOVERY_ENABLED: true,
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
// The real hooks run; only the HTTP client is replaced. It rejects with the
// error body itself, as the axios interceptor in src/utils/axios.js does.
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    gateway: {
      config: () => "/config/",
      providers: () => "/providers/",
      updateProvider: () => "/update-provider/",
      providerCredentials: { fetchModels: "/fetch_models/" },
    },
  },
}));

const LOOKUP_REFUSED = {
  status: false,
  code: "provider_auth_rejected",
  message: "Provider denied model lookup. Check the API key and permissions.",
  statusCode: 502,
};
const LOOKUP_FAILED = {
  status: false,
  code: "error",
  message:
    "Could not load the provider's models. Check the base URL or enter model IDs manually.",
  statusCode: 502,
};
const SAVED = {
  name: "openai",
  config: { base_url: "https://api.openai.com", api_format: "openai" },
};
// Deepgram's refusal: an empty list with the reason.
const LISTED_NOTHING_REFUSED = {
  data: {
    result: {
      models: [],
      error: "Failed to fetch models from provider",
      code: "provider_authentication_failed",
    },
  },
};
const REFUSED_TEXT = /The provider refused this key/;
const REPLACE_TITLE = "Replace the saved key with a refused one?";
// The dialog's 600 ms fetch debounce plus a loaded host.
const DEBOUNCED = { timeout: 4000 };

let typedLookup;

const postsTo = (url) =>
  axios.post.mock.calls.filter(([calledUrl]) => calledUrl === url);
const typedLookups = () =>
  postsTo("/fetch_models/").filter(([, body]) => body.api_key);
const savedConfig = () => postsTo("/update-provider/")[0][1].config;
const keyField = () => screen.getByLabelText(/^API key/);
const typeKey = (value) => fireEvent.change(keyField(), { target: { value } });
const press = (name) => userEvent.click(screen.getByRole("button", { name }));

function openDialog(props = {}) {
  const client = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  });
  const dialog = (own) => (
    <QueryClientProvider client={client}>
      <AddProviderDialog open onClose={vi.fn()} gatewayId="gw-1" {...own} />
    </QueryClientProvider>
  );
  const { rerender } = render(dialog(props));
  return { change: (next) => rerender(dialog({ ...props, ...next })) };
}

const typeModel = (value) => {
  const models = screen.getByLabelText("Model ID");
  fireEvent.change(models, { target: { value } });
  fireEvent.keyDown(models, { key: "Enter" });
};

// A lookup that is answered when the test says so.
function openLookup() {
  let answer;
  const open = new Promise((resolve, reject) => {
    answer = { resolve, reject };
  });
  typedLookup = () => open;
  return answer;
}

async function replaceKeyWith(value) {
  const dialog = openDialog({ provider: SAVED });
  fireEvent.click(await screen.findByTestId("update-provider-key-btn"));
  typeKey(value);
  return dialog;
}

beforeEach(() => {
  typedLookup = () => Promise.reject(LOOKUP_REFUSED);
  axios.post.mockReset();
  axios.post.mockImplementation((url, body) => {
    if (url === "/update-provider/") {
      return Promise.resolve({ data: { result: { gateway_synced: true } } });
    }
    if (body.api_key) return typedLookup(body);
    return Promise.resolve({ data: { result: { models: ["gpt-4o"] } } });
  });
});

describe("AddProviderDialog with a key the provider refuses", () => {
  it("says so on the key field and keeps the saved key until the user confirms", async () => {
    await replaceKeyWith("sk-refused");

    expect(
      await screen.findByText(REFUSED_TEXT, {}, DEBOUNCED),
    ).toHaveTextContent("The saved key stays in use until you save a new one.");
    expect(keyField()).toHaveAttribute("aria-invalid", "true");

    await press("Save changes");
    const confirm = (await screen.findByText(REPLACE_TITLE)).closest(
      '[role="dialog"]',
    );
    expect(postsTo("/update-provider/")).toHaveLength(0);

    await userEvent.click(
      within(confirm).getByRole("button", { name: "Go back" }),
    );
    await waitFor(() => expect(screen.queryByText(REPLACE_TITLE)).toBeNull());
    expect(postsTo("/update-provider/")).toHaveLength(0);
    expect(keyField()).toHaveValue("sk-refused");
  });

  it("saves the refused key once the user confirms, for a key that may not list models", async () => {
    await replaceKeyWith("sk-limited");
    await screen.findByText(REFUSED_TEXT, {}, DEBOUNCED);

    await press("Save changes");
    await userEvent.click(
      await screen.findByRole("button", { name: "Save this key anyway" }),
    );

    await waitFor(() => expect(postsTo("/update-provider/")).toHaveLength(1));
    expect(savedConfig()).toMatchObject({
      api_key: "sk-limited",
      models: ["gpt-4o"],
    });
  });

  it("drops the refusal as soon as the key is changed", async () => {
    await replaceKeyWith("sk-refused");
    await screen.findByText(REFUSED_TEXT, {}, DEBOUNCED);

    typedLookup = () =>
      Promise.resolve({ data: { result: { models: ["gpt-4o"] } } });
    typeKey("sk-good");
    expect(screen.queryByText(REFUSED_TEXT)).toBeNull();
    await waitFor(
      () =>
        expect(
          screen.getByRole("button", { name: "Save changes" }),
        ).toBeEnabled(),
      DEBOUNCED,
    );

    await press("Save changes");
    await waitFor(() => expect(postsTo("/update-provider/")).toHaveLength(1));
    expect(screen.queryByText(REPLACE_TITLE)).toBeNull();
    expect(savedConfig().api_key).toBe("sk-good");
  });

  it("does not ask when the lookup failed without a verdict on the key", async () => {
    typedLookup = () => Promise.reject(LOOKUP_FAILED);
    await replaceKeyWith("sk-unknown");
    await screen.findByText(LOOKUP_FAILED.message, {}, DEBOUNCED);

    expect(screen.queryByText(REFUSED_TEXT)).toBeNull();
    await press("Save changes");
    await waitFor(() => expect(postsTo("/update-provider/")).toHaveLength(1));
    expect(screen.queryByText(REPLACE_TITLE)).toBeNull();
  });

  it("asks before it adds a provider with a refused key and hand-typed models", async () => {
    openDialog();
    typeKey("sk-refused");
    expect(
      await screen.findByText(REFUSED_TEXT, {}, DEBOUNCED),
    ).not.toHaveTextContent("saved key");

    typeModel("gpt-4o");
    await press("Add provider");

    expect(
      await screen.findByText("Save a key the provider refused?"),
    ).toBeVisible();
    expect(postsTo("/update-provider/")).toHaveLength(0);
  });

  it("waits for the answer about the key when Save is pressed before it", async () => {
    const answer = openLookup();
    await replaceKeyWith("sk-refused");
    typeModel("gpt-4o-mini");
    await press("Save changes");

    expect(
      await screen.findByRole("button", { name: "Checking the key..." }),
    ).toBeDisabled();
    await waitFor(
      () => expect(typedLookups()).toHaveLength(1),
      DEBOUNCED,
    );
    expect(postsTo("/update-provider/")).toHaveLength(0);

    answer.reject(LOOKUP_REFUSED);
    expect(await screen.findByText(REPLACE_TITLE)).toBeVisible();
    expect(postsTo("/update-provider/")).toHaveLength(0);
  });

  it("goes on with the save by itself when the key is accepted", async () => {
    const answer = openLookup();
    await replaceKeyWith("sk-good");
    typeModel("gpt-4o-mini");
    await press("Save changes");
    expect(postsTo("/update-provider/")).toHaveLength(0);

    answer.resolve({ data: { result: { models: ["gpt-4o"] } } });
    await waitFor(
      () => expect(postsTo("/update-provider/")).toHaveLength(1),
      DEBOUNCED,
    );
    expect(savedConfig()).toMatchObject({
      api_key: "sk-good",
      models: ["gpt-4o", "gpt-4o-mini"],
    });
  });

  it("does not save by itself after a field was changed", async () => {
    const answer = openLookup();
    await replaceKeyWith("sk-good");
    typeModel("gpt-4o-mini");
    await press("Save changes");
    await screen.findByRole("button", { name: "Checking the key..." });
    await waitFor(
      () => expect(typedLookups()).toHaveLength(1),
      DEBOUNCED,
    );

    typeModel("gpt-4.1");
    expect(
      await screen.findByRole("button", { name: "Save changes" }),
    ).toBeEnabled();
    answer.resolve({ data: { result: { models: ["gpt-4o"] } } });
    await waitFor(() => expect(screen.queryByText(/Loading/)).toBeNull());
    expect(postsTo("/update-provider/")).toHaveLength(0);
  });

  it("does not hold the save for a provider that does not answer", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      openLookup();
      await replaceKeyWith("sk-unknown");
      typeModel("gpt-4o-mini");
      fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
      await screen.findByRole("button", { name: "Checking the key..." });
      await vi.advanceTimersByTimeAsync(9000);
      expect(postsTo("/update-provider/")).toHaveLength(0);

      await vi.advanceTimersByTimeAsync(2000);
      expect(postsTo("/update-provider/")).toHaveLength(1);
      expect(screen.queryByText(REPLACE_TITLE)).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("does not hold a new provider, which has no working key to lose", async () => {
    openLookup();
    openDialog();
    typeKey("sk-unknown");
    typeModel("gpt-4o");
    await press("Add provider");

    await waitFor(() => expect(postsTo("/update-provider/")).toHaveLength(1));
  });

  it("asks when the refusal comes as an empty list", async () => {
    typedLookup = () => Promise.resolve(LISTED_NOTHING_REFUSED);
    openDialog();
    typeKey("sk-refused");
    typeModel("nova-3");
    await press("Add provider");

    expect(
      await screen.findByText(
        "Save a key the provider refused?",
        {},
        DEBOUNCED,
      ),
    ).toBeVisible();
    expect(postsTo("/update-provider/")).toHaveLength(0);
  });

  it("saves once when the question is confirmed twice", async () => {
    await replaceKeyWith("sk-limited");
    await screen.findByText(REFUSED_TEXT, {}, DEBOUNCED);
    await press("Save changes");

    const confirm = await screen.findByRole("button", {
      name: "Save this key anyway",
    });
    fireEvent.click(confirm);
    fireEvent.click(confirm);

    await waitFor(() => expect(postsTo("/update-provider/")).toHaveLength(1));
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(postsTo("/update-provider/")).toHaveLength(1);
  });

  it("closes the question when the provider changes underneath", async () => {
    const dialog = await replaceKeyWith("sk-refused");
    await screen.findByText(REFUSED_TEXT, {}, DEBOUNCED);
    await press("Save changes");
    await screen.findByText(REPLACE_TITLE);

    dialog.change({
      provider: { ...SAVED, config: { ...SAVED.config, default_timeout: 45 } },
    });

    await waitFor(() => expect(screen.queryByText(REPLACE_TITLE)).toBeNull());
    expect(postsTo("/update-provider/")).toHaveLength(0);
  });
});
