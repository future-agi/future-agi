import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import { enqueueSnackbar } from "notistack";

import axios from "src/utils/axios";
import { validateContractedRequestConfig } from "src/api/contracts/openapi-contract";
import ProviderDetailDrawer from "../ProviderDetailDrawer";
import ProviderList from "../ProviderList";

vi.mock("ag-grid-react", async () => await import("./grid-mock"));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/hooks/use-responsive", () => ({ useResponsive: () => false }));
vi.mock("../hooks/useGatewayConfig", () => ({
  isSavedButNotApplied: () => false,
  useRemoveProvider: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../AddProviderDialog", () => ({ default: () => null }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, post: vi.fn() },
  };
});

const SECRET = "sk-proj-SECRETVALUE-a1b2";

const row = (config, overrides = {}) => ({
  id: "openai",
  name: "openai",
  displayName: "OpenAI",
  baseUrl: "https://llm.example.com",
  apiFormat: "openai",
  models: [],
  status: "healthy",
  statusReason: "",
  requests: null,
  avgLatencyMs: null,
  errorRate: null,
  config,
  ...overrides,
});

const renderDrawer = ({ canWrite = true, config } = {}) =>
  render(
    <ProviderDetailDrawer
      row={row(
        config || {
          id: "11111111-2222-3333-4444-555555555555",
          key_hint: { fragment: "sk-proj-…a1b2", added_by_role: "Admin" },
        },
      )}
      onClose={vi.fn()}
      canWrite={canWrite}
      onEdit={vi.fn()}
      onRemove={vi.fn()}
      orgProviders={[]}
    />,
  );

const renderList = ({ canWrite = true, config, overrides } = {}) =>
  render(
    <ProviderList
      rows={[
        row(
          config || {
            id: "11111111-2222-3333-4444-555555555555",
            key_hint: { fragment: "sk-proj-…a1b2", added_by_role: "Admin" },
          },
          overrides,
        ),
      ]}
      loading={false}
      gatewayId="default"
      canWrite={canWrite}
    />,
  );

const result = (r) => ({ data: { status: true, result: r } });
const click = async () => {
  await userEvent.click(
    screen.getByRole("button", { name: /test connection/i }),
  );
};

describe("Provider drawer: test connection", () => {
  beforeEach(() => vi.clearAllMocks());

  it("is hidden for a Member or Viewer", () => {
    renderDrawer({ canWrite: false });
    expect(
      screen.queryByRole("button", { name: /test connection/i }),
    ).toBeNull();
  });

  it("is hidden when the provider has no credential id", () => {
    renderDrawer({ config: {} });
    expect(
      screen.queryByRole("button", { name: /test connection/i }),
    ).toBeNull();
  });

  it("sends the empty body the API contract requires, with a timeout", async () => {
    axios.post.mockResolvedValue(
      result({ outcome: "connected", message: "Connected.", code: null }),
    );
    renderDrawer();
    await click();
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    const [url, body, config] = axios.post.mock.calls[0];
    expect(body).toEqual({});
    expect(config?.timeout).toBeGreaterThan(15000);
    const check = validateContractedRequestConfig({
      method: "post",
      url,
      data: body,
    });
    expect(check.ok).toBe(true);
    const bodyless = validateContractedRequestConfig({ method: "post", url });
    expect(bodyless.ok).toBe(false);
  });

  it("posts to the credential's test URL with no key in the body", async () => {
    axios.post.mockResolvedValue(
      result({ outcome: "connected", message: "Connected.", code: null }),
    );
    renderDrawer();
    await click();
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    const [url, body] = axios.post.mock.calls[0];
    expect(url).toContain(
      "/agentcc/provider-credentials/11111111-2222-3333-4444-555555555555/test/",
    );
    expect(JSON.stringify(body ?? {})).not.toMatch(/api_key|sk-/);
    expect(await screen.findByText("Connected")).toBeInTheDocument();
    expect(screen.queryByText(SECRET)).toBeNull();
  });

  it("shows the reason when the provider refused the key", async () => {
    axios.post.mockResolvedValue(
      result({
        outcome: "refused",
        message: "The provider rejected the key.",
        code: "provider_authentication_failed",
      }),
    );
    renderDrawer();
    await click();
    expect(
      await screen.findByText("Refused: The provider rejected the key."),
    ).toBeInTheDocument();
  });

  it("shows a timeout", async () => {
    axios.post.mockResolvedValue(
      result({
        outcome: "timeout",
        message: "The provider did not answer in time.",
        code: "provider_timeout",
      }),
    );
    renderDrawer();
    await click();
    expect(
      await screen.findByText(
        "Timed out: The provider did not answer in time.",
      ),
    ).toBeInTheDocument();
  });

  it("shows the message for other outcomes", async () => {
    axios.post.mockResolvedValue(
      result({
        outcome: "not_tested",
        message: "This provider type is not tested from here.",
        code: "provider_test_unsupported",
      }),
    );
    renderDrawer();
    await click();
    expect(
      await screen.findByText("This provider type is not tested from here."),
    ).toBeInTheDocument();
  });

  it("shows the server's message on an HTTP 429", async () => {
    axios.post.mockRejectedValue({
      response: {
        status: 429,
        data: { detail: "Request was throttled. Try again in 30 seconds." },
      },
    });
    renderDrawer();
    await click();
    expect(
      await screen.findByText(/Request was throttled/),
    ).toBeInTheDocument();
  });

  it("shows a generic message when the error has none", async () => {
    axios.post.mockRejectedValue(new Error("Network Error"));
    renderDrawer();
    await click();
    expect(
      await screen.findByText("Could not test the connection."),
    ).toBeInTheDocument();
  });
});

describe("Provider list row: test connection", () => {
  beforeEach(() => vi.clearAllMocks());

  it("disables row Test for a Member or Viewer", () => {
    renderList({ canWrite: false });
    expect(
      screen.getByRole("button", { name: "Test provider openai" }),
    ).toBeDisabled();
  });

  it("disables row Test when the provider has no credential id", () => {
    renderList({ config: {} });
    expect(
      screen.getByRole("button", { name: "Test provider openai" }),
    ).toBeDisabled();
  });

  it("posts empty body to providerCredentialTest(id) instead of fetch_models and reports Connected", async () => {
    axios.post.mockResolvedValue(
      result({ outcome: "connected", message: "Connected.", code: null }),
    );
    renderList();
    await userEvent.click(
      screen.getByRole("button", { name: "Test provider openai" }),
    );
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    const [url, body, config] = axios.post.mock.calls[0];
    expect(url).toContain(
      "/agentcc/provider-credentials/11111111-2222-3333-4444-555555555555/test/",
    );
    expect(url).not.toContain("fetch_models");
    expect(body).toEqual({});
    expect(config?.timeout).toBeGreaterThan(15000);
    expect(
      validateContractedRequestConfig({ method: "post", url, data: body }).ok,
    ).toBe(true);
    const badge = await screen.findByTestId("test-result-openai");
    expect(badge).toHaveTextContent(/^Connected · \d+ms$/);
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      expect.stringMatching(/^OpenAI: Connected \(\d+ms\)$/),
      { variant: "success" },
    );
    expect(screen.queryByText(SECRET)).toBeNull();
  });

  it("surfaces a refused invalid OpenRouter key without false-green success", async () => {
    axios.post.mockResolvedValue(
      result({
        outcome: "refused",
        message:
          "Provider rejected the credential. Check its permissions or rotate it, then retry.",
        code: "provider_authentication_failed",
      }),
    );
    renderList({
      config: { id: "22222222-3333-4444-5555-666666666666" },
      overrides: {
        id: "openrouter",
        name: "openrouter",
        displayName: "OpenRouter",
        baseUrl: "https://openrouter.ai/api/v1",
      },
    });
    await userEvent.click(
      screen.getByRole("button", { name: "Test provider openrouter" }),
    );
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post.mock.calls[0][0]).toContain(
      "/agentcc/provider-credentials/22222222-3333-4444-5555-666666666666/test/",
    );
    const badge = await screen.findByTestId("test-result-openrouter");
    expect(badge).toHaveTextContent(/^Refused · \d+ms$/);
    expect(badge.textContent).not.toMatch(/200 OK|Connected/i);
    expect(badge).toHaveAttribute(
      "title",
      "Refused: Provider rejected the credential. Check its permissions or rotate it, then retry.",
    );
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "OpenRouter: Refused: Provider rejected the credential. Check its permissions or rotate it, then retry.",
      { variant: "error" },
    );
  });

  it("surfaces timeout, not_tested, and HTTP 429 throttle errors on row Test", async () => {
    axios.post
      .mockResolvedValueOnce(
        result({
          outcome: "timeout",
          message: "The provider did not answer in time.",
          code: "provider_timeout",
        }),
      )
      .mockResolvedValueOnce(
        result({
          outcome: "not_tested",
          message: "This provider type is not tested from here.",
          code: "provider_test_unsupported",
        }),
      )
      .mockRejectedValueOnce({
        response: {
          status: 429,
          data: { detail: "Request was throttled. Try again in 30 seconds." },
        },
      });

    renderList();
    const btn = screen.getByRole("button", { name: "Test provider openai" });

    await userEvent.click(btn);
    expect(await screen.findByTestId("test-result-openai")).toHaveTextContent(
      /^Timed out · \d+ms$/,
    );

    await userEvent.click(btn);
    await waitFor(() =>
      expect(screen.getByTestId("test-result-openai")).toHaveTextContent(
        "Not tested",
      ),
    );

    await userEvent.click(btn);
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenLastCalledWith(
        "OpenAI: Request was throttled. Try again in 30 seconds.",
        { variant: "warning" },
      ),
    );
    // The refused test says nothing about the provider: its row stays.
    expect(screen.getByTestId("test-result-openai")).toHaveTextContent(
      "Not tested",
    );
  });
});
