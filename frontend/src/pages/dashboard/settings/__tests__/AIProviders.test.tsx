import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import type { ThemeOptions } from "@mui/material/styles";
import { Controller } from "react-hook-form";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter, useNavigate } from "react-router-dom";
import { palette } from "src/theme/palette";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
  delete: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: mocks.get,
    post: mocks.post,
    patch: mocks.patch,
    delete: mocks.delete,
  },
  endpoints: {
    develop: {
      apiKey: {
        status: "/api-keys/status/",
        create: "/api-keys/create/",
        update: "/api-keys/update/",
        delete: (id: string) => `/api-keys/delete/${id}/`,
      },
    },
    settings: {
      customModal: {
        getCustomModal: "/custom-models/",
        editCustomModel: "/custom-models/edit/",
        deleteModel: "/custom-models/delete/",
      },
    },
  },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/utils/Mixpanel", () => ({ trackEvent: vi.fn(), Events: {} }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/develop-detail/Common/ConfigureKeys/KeyCard", () => ({
  // eslint-disable-next-line react/prop-types -- a stand-in card; its props are the real component's
  default: ({ data }: { data?: { display_name?: string } }) => (
    <div data-testid="provider">{data?.display_name}</div>
  ),
}));
vi.mock("src/components/image", () => ({
  // eslint-disable-next-line react/prop-types -- minimal image stand-in for jsdom
  default: ({ alt }: { alt?: string }) => <img alt={alt || ""} />,
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/components/form-code-editor", () => ({
  // eslint-disable-next-line react/prop-types -- lightweight editor bound to react-hook-form
  FormCodeEditor: ({
    control,
    fieldName,
  }: {
    control: any;
    fieldName: string;
  }) => (
    <Controller
      control={control}
      name={fieldName}
      render={({ field }) => (
        <textarea
          aria-label="JSON configuration"
          value={field.value ?? ""}
          onChange={(event) => field.onChange(event.target.value)}
        />
      )}
    />
  ),
}));
vi.mock("../AddCustomModal", () => ({ default: () => null }));

import AIProviders from "../AIProviders";

const PROVIDERS = ["TypeSafe", "OpenAI", "Anthropic"].map((name) => ({
  provider: name.toLowerCase(),
  display_name: name,
  type: "text",
  has_key: false,
}));

// Moves to another URL on the same page, as a link or the browser would.
function GoTo() {
  const navigate = useNavigate();
  return (
    <>
      <button type="button" onClick={() => navigate("/providers")}>
        Without provider
      </button>
      <button
        type="button"
        onClick={() => navigate("/providers?provider=openai")}
      >
        To OpenAI
      </button>
      <button type="button" onClick={() => navigate(-1)}>
        Back
      </button>
    </>
  );
}

function renderAt(url: string) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <HelmetProvider>
      <QueryClientProvider client={client}>
        <ThemeProvider
          theme={createTheme({ palette: palette("light") } as ThemeOptions)}
        >
          <MemoryRouter initialEntries={[url]}>
            <AIProviders />
            <GoTo />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </HelmetProvider>,
  );
  return client;
}

const search = () => screen.getByPlaceholderText("Search AI Provider");
const listed = () =>
  screen.queryAllByTestId("provider").map((card) => card.textContent);

beforeEach(() => {
  vi.clearAllMocks();
  mocks.post.mockResolvedValue({ data: { status: true } });
  mocks.patch.mockResolvedValue({ data: { status: true } });
  mocks.delete.mockResolvedValue({ data: { status: true } });
  mocks.get.mockImplementation((url: string) =>
    Promise.resolve(
      url === "/api-keys/status/"
        ? { data: { result: { providers: PROVIDERS } } }
        : { data: { results: [] } },
    ),
  );
});

describe("AI Providers opened from a provider link", () => {
  it("searches to the provider, and searches again when the link changes", async () => {
    renderAt("/providers?provider=typesafe");
    expect(
      await screen.findByPlaceholderText("Search AI Provider"),
    ).toHaveValue("typesafe");
    await waitFor(() => expect(listed()).toEqual(["TypeSafe"]));
    fireEvent.click(screen.getByRole("button", { name: "To OpenAI" }));
    expect(search()).toHaveValue("openai");
    await waitFor(() => expect(listed()).toEqual(["OpenAI"]));
    fireEvent.click(screen.getByRole("button", { name: "Without provider" }));
    expect(search()).toHaveValue("");
    await waitFor(() => expect(listed()).toHaveLength(PROVIDERS.length));
  });

  it("shows the linked provider when Back returns to its link from another category", async () => {
    renderAt("/providers?provider=typesafe");
    await waitFor(() => expect(listed()).toEqual(["TypeSafe"]));
    fireEvent.click(screen.getByRole("button", { name: "Without provider" }));
    await waitFor(() => expect(listed()).toHaveLength(PROVIDERS.length));
    fireEvent.click(screen.getByRole("button", { name: /^Custom model/ }));
    expect(listed()).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(search()).toHaveValue("typesafe");
    await waitFor(() => expect(listed()).toEqual(["TypeSafe"]));
  });

  it("keeps the picked category when a link drops its provider", async () => {
    renderAt("/providers?provider=typesafe");
    await waitFor(() => expect(listed()).toEqual(["TypeSafe"]));
    fireEvent.click(screen.getByRole("button", { name: /^Custom model/ }));
    fireEvent.click(screen.getByRole("button", { name: "Without provider" }));
    // Still on Custom model: its own search, cleared, and no provider cards.
    expect(screen.getByPlaceholderText("Search Custom Model")).toHaveValue("");
    expect(listed()).toEqual([]);
  });

  it("keeps what the user types, including clearing it", async () => {
    renderAt("/providers?provider=typesafe");
    const field = await screen.findByPlaceholderText("Search AI Provider");
    await waitFor(() => expect(listed()).toEqual(["TypeSafe"]));
    fireEvent.change(field, { target: { value: "" } });
    expect(search()).toHaveValue("");
    await waitFor(() => expect(listed()).toHaveLength(PROVIDERS.length));
    fireEvent.change(search(), { target: { value: "anth" } });
    expect(search()).toHaveValue("anth");
    fireEvent.click(screen.getByRole("button", { name: "To OpenAI" }));
    expect(search()).toHaveValue("openai");
  });
});

describe("AI Providers empty and filter states", () => {
  it("says a search matched nothing and clears it, not that no models are added", async () => {
    renderAt("/providers");
    await waitFor(() => expect(listed()).toHaveLength(PROVIDERS.length));
    fireEvent.change(search(), { target: { value: "zzz" } });
    expect(
      await screen.findByText("No AI providers match “zzz”"),
    ).toBeInTheDocument();
    expect(screen.queryByText("No Models Added")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    expect(search()).toHaveValue("");
    // At once, not after the search's debounce.
    expect(screen.queryByText(/No AI providers match/)).not.toBeInTheDocument();
    await waitFor(() => expect(listed()).toHaveLength(PROVIDERS.length));
  });

  it("names what the picked category searches when nothing matches", async () => {
    renderAt("/providers");
    await waitFor(() => expect(listed()).toHaveLength(PROVIDERS.length));
    fireEvent.click(screen.getByRole("button", { name: /^Custom model/ }));
    fireEvent.change(screen.getByPlaceholderText("Search Custom Model"), {
      target: { value: "zzz" },
    });
    expect(
      await screen.findByText("No custom models match “zzz”"),
    ).toBeInTheDocument();
  });

  it("keeps the first-run state for an account with nothing added", async () => {
    mocks.get.mockImplementation((url: string) =>
      Promise.resolve(
        url === "/api-keys/status/"
          ? { data: { result: { providers: [] } } }
          : { data: { results: [] } },
      ),
    );
    renderAt("/providers");
    expect(await screen.findByText("No Models Added")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Clear filters" }),
    ).not.toBeInTheDocument();
  });

  it("shows the selected category as neutral, not purple", async () => {
    const theme = createTheme({ palette: palette("light") } as ThemeOptions);
    renderAt("/providers");
    await waitFor(() => expect(listed()).toHaveLength(PROVIDERS.length));
    const all = screen.getByRole("button", { name: /^All \(/ });
    expect(all).toHaveStyle({
      color: theme.palette.text.primary,
      borderColor: theme.palette.text.secondary,
    });
  });
});

describe("AI Providers rejected key banner", () => {
  const TITLE = "OpenAI rejected the saved API key";
  const REJECTED_AT = "2026-12-09T10:30:00Z";
  // The saved OpenAI key was rejected. Its row also carries the masked key
  // and an error class; neither may reach the page.
  const MASKED_KEY = "sk-op****9xyz";
  const ERROR_CLASS = "AuthenticationError";
  const providersWith = (failedAt: string | null) =>
    PROVIDERS.map((p) =>
      p.provider === "openai"
        ? {
            ...p,
            has_key: true,
            masked_key: MASKED_KEY,
            auth_failed_at: failedAt,
            auth_error_class: ERROR_CLASS,
          }
        : { ...p, masked_key: null, auth_failed_at: null },
    );
  const serve = (providers: unknown[]) =>
    mocks.get.mockImplementation((url: string) =>
      Promise.resolve(
        url === "/api-keys/status/"
          ? { data: { result: { providers } } }
          : { data: { results: [] } },
      ),
    );
  const rejections = () =>
    screen
      .queryAllByRole("alert")
      .filter((node) =>
        node.textContent?.includes("rejected the saved API key"),
      );

  it("warns on the page even when a provider link or a search shows another provider", async () => {
    serve(providersWith(REJECTED_AT));
    renderAt("/providers?provider=typesafe");
    await waitFor(() => expect(listed()).toEqual(["TypeSafe"]));
    expect(rejections()).toHaveLength(1);
    expect(rejections()[0]).toHaveTextContent(TITLE);
    fireEvent.change(search(), { target: { value: "anth" } });
    await waitFor(() => expect(listed()).toEqual(["Anthropic"]));
    expect(rejections()).toHaveLength(1);
    expect(rejections()[0]).toHaveTextContent(TITLE);
  });

  it("shows no key text", async () => {
    serve(providersWith(REJECTED_AT));
    renderAt("/providers");
    await waitFor(() => expect(rejections()).toHaveLength(1));
    // The cards are stand-ins here, so any key text would be the banner's.
    expect(document.body.innerHTML).not.toContain(MASKED_KEY);
    expect(document.body.innerHTML).not.toContain(ERROR_CLASS);
  });

  it("goes away once the refetched provider status clears the rejection", async () => {
    serve(providersWith(REJECTED_AT));
    const client = renderAt("/providers");
    await waitFor(() => expect(rejections()).toHaveLength(1));
    // What a replaced key or a successful call leaves; saving a key
    // invalidates this query.
    serve(providersWith(null));
    await act(() => client.invalidateQueries({ queryKey: ["api-key-status"] }));
    await waitFor(() => expect(rejections()).toEqual([]));
    expect(listed()).toHaveLength(PROVIDERS.length);
  });
});

describe("AI Providers routes platform calls through the AI Gateway", () => {
  it("does not show the retired direct-call bypass disclosure", async () => {
    renderAt("/providers");
    await screen.findByText("OpenAI");
    expect(
      screen.queryByText(
        /call the provider directly with these keys, so AI Gateway logs, budgets and guardrails do not apply/,
      ),
    ).toBeNull();
  });
});

describe("AI Providers real CustomModalKeyCard and CloudProviderCard controls", () => {
  const CLOUD_AND_CUSTOM_PROVIDERS = [
    {
      id: "cloud-bedrock-1",
      provider: "bedrock",
      display_name: "AWS Bedrock",
      type: "json",
      has_key: true,
      masked_key: { aws_region: "us-east-1" },
      logo_url: "/bedrock.svg",
    },
    {
      id: "cloud-vertex-2",
      provider: "vertex_ai",
      display_name: "Vertex AI",
      type: "json",
      has_key: false,
      masked_key: null,
      logo_url: "/vertex.svg",
    },
  ];

  const CUSTOM_MODELS = [
    {
      id: "custom-model-1",
      user_model_id: "acme-vllm-70b",
      model_name: "acme-vllm-70b",
      provider: "custom",
      config_json: {
        api_base: "https://llm.example.test/v1",
        customProvider: true,
      },
      input_token_cost: 0.001,
      output_token_cost: 0.002,
    },
  ];

  beforeEach(() => {
    mocks.get.mockImplementation((url: string) =>
      Promise.resolve(
        url === "/api-keys/status/"
          ? { data: { result: { providers: CLOUD_AND_CUSTOM_PROVIDERS } } }
          : { data: { results: CUSTOM_MODELS } },
      ),
    );
  });

  it("saves a new cloud provider JSON credential via CloudProviderCard", async () => {
    renderAt("/providers");
    fireEvent.click(
      await screen.findByRole("button", { name: /^Default cloud providers/ }),
    );
    expect(await screen.findByText(/Vertex AI/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Add" }));
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByText(/Configure .*Vertex AI/),
    ).toBeInTheDocument();

    const editor = within(dialog).getByLabelText("JSON configuration");
    fireEvent.change(editor, {
      target: { value: JSON.stringify({ project_id: "demo-proj" }) },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(mocks.post).toHaveBeenCalledWith("/api-keys/create/", {
        provider: "vertex_ai",
        key: JSON.stringify({ project_id: "demo-proj" }),
      }),
    );
  });

  it("edits and deletes an existing cloud provider credential via CloudProviderCard", async () => {
    renderAt("/providers");
    expect(await screen.findByText("AWS Bedrock")).toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", { name: /^Default cloud providers/ }),
    );
    const editButtons = await screen.findAllByRole("button", { name: "Edit" });
    fireEvent.click(editButtons[0]);

    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByText("Configure AWS Bedrock"),
    ).toBeInTheDocument();
    const editor = within(dialog).getByLabelText("JSON configuration");
    fireEvent.change(editor, {
      target: { value: JSON.stringify({ aws_region: "us-west-2" }) },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(mocks.post).toHaveBeenCalledWith("/api-keys/update/", {
        provider: "bedrock",
        key: JSON.stringify({ aws_region: "us-west-2" }),
      }),
    );

    const deleteButtons = screen.getAllByRole("button", { name: "Delete" });
    fireEvent.click(deleteButtons[0]);
    const confirmDialog = await screen.findByRole("dialog");
    fireEvent.click(
      within(confirmDialog).getByRole("button", { name: "Delete" }),
    );

    await waitFor(() =>
      expect(mocks.delete).toHaveBeenCalledWith(
        "/api-keys/delete/cloud-bedrock-1/",
      ),
    );
  });

  it("lists, edits, and deletes a custom model via CustomModalKeyCard", async () => {
    renderAt("/providers");
    expect(await screen.findByText("acme-vllm-70b")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /^Custom model/ }));
    const editBtn = await screen.findByRole("button", { name: "Edit" });
    fireEvent.click(editBtn);

    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByText("Configure acme-vllm-70b"),
    ).toBeInTheDocument();
    const editor = within(dialog).getByLabelText("JSON configuration");
    fireEvent.change(editor, {
      target: {
        value: JSON.stringify({
          api_base: "https://llm-v2.example.test/v1",
          customProvider: true,
        }),
      },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(mocks.patch).toHaveBeenCalledWith(
        "/custom-models/edit/",
        expect.objectContaining({
          id: "custom-model-1",
          config_json: expect.objectContaining({
            api_base: "https://llm-v2.example.test/v1",
            customProvider: true,
          }),
        }),
      ),
    );

    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    const confirmDialog = await screen.findByRole("dialog");
    fireEvent.click(
      within(confirmDialog).getByRole("button", { name: "Delete" }),
    );

    await waitFor(() =>
      expect(mocks.delete).toHaveBeenCalledWith("/custom-models/delete/", {
        data: { ids: ["custom-model-1"] },
      }),
    );
  });
});
