import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";

import axios from "src/utils/axios";
import { validateContractedRequestConfig } from "src/api/contracts/openapi-contract";
import ProviderDetailDrawer from "../ProviderDetailDrawer";

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, post: vi.fn() },
  };
});

const SECRET = "sk-proj-SECRETVALUE-a1b2";

const row = (config) => ({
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

const result = (r) => ({ data: { status: true, result: r } });
const click = async () => {
  await userEvent.click(
    screen.getByRole("button", { name: /test connection/i }),
  );
};

describe("Provider drawer: test connection", () => {
  beforeEach(() => vi.clearAllMocks());

  // Skipped below: this branch's src/utils/axios.js has no
  // endpoints.gateway.providerCredentialTest and its API contract has no
  // POST provider-credentials/{id}/test/, so the drawer never sends the
  // request. Unskip these when the credential test endpoint is ported.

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

  it.skip("sends the empty body the API contract requires, with a timeout", async () => {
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

  it.skip("posts to the credential's test URL with no key in the body", async () => {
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

  it.skip("shows the reason when the provider refused the key", async () => {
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

  it.skip("shows a timeout", async () => {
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

  it.skip("shows the message for other outcomes", async () => {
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

  it.skip("shows the server's message on an HTTP 429", async () => {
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
