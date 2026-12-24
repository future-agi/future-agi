import React from "react";
import PropTypes from "prop-types";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";

// Keep the real `endpoints` so the URLs are the ones the page really reads.
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { get: vi.fn(), post: vi.fn() } };
});

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ orgLimit: {} }),
}));

vi.mock("react-router", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, useParams: () => ({ agentDefinitionId: "agent-1" }) };
});

vi.mock("src/api/knowledge-base/files", () => ({
  useKnowledgeBaseList: () => ({ data: [] }),
}));

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    enqueueSnackbar: vi.fn(),
    useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
  };
});

vi.mock("src/utils/Mixpanel", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, trackEvent: vi.fn(), handleOnDocsClicked: vi.fn() };
});

const { default: axios, endpoints } = await import("src/utils/axios");
const { enqueueSnackbar } = await import("notistack");
const { handleError } = await import("src/utils/queryErrorHandler");
const { default: AgentConfigurationView } = await import(
  "../AgentConfiguration/AgentConfigurationView"
);
const { describeConfigurationHealth } = await import(
  "../AgentConfiguration/providerConnectionHealth"
);

const AGENT_URL = endpoints.agentDefinitions.detail("agent-1");
const PROVIDER_URL = endpoints.agentDefinitions.observabilityProvider("prov-1");

const testTheme = createTheme({
  palette: palette("light"),
  spacing: (factor) => `${0.25 * factor}rem`,
});

function Providers({ children }) {
  // The app's own failed-read handler, so an unhandled error would toast.
  const client = new QueryClient({
    queryCache: new QueryCache({ onError: handleError }),
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return (
    <QueryClientProvider client={client}>
      <ThemeProvider theme={testTheme}>{children}</ThemeProvider>
    </QueryClientProvider>
  );
}
Providers.propTypes = { children: PropTypes.node };

// A hosted Retell agent with an assistant ID, no key, and call import on.
const RETELL_NO_KEY = {
  id: "v1",
  agent_kind: "hosted",
  configuration_snapshot: {
    agent_name: "Support agent",
    agent_type: "voice",
    provider: "retell",
    authentication_method: "api_key",
    languages: ["en"],
    assistant_id: "agent_abc",
    observability_enabled: true,
    description: "Answers support questions",
    inbound: true,
    contact_number: "",
    commit_message: "",
  },
};

const NEXT_RETRY = "2099-01-01T15:30:00+00:00";
const MISSING_KEY = {
  status: "error",
  last_error_code: "missing_api_key",
  last_error_at: "2026-11-18T14:30:00+00:00",
  consecutive_failures: 3,
  next_retry_at: NEXT_RETRY,
};

function serve({ health, providerId = "prov-1", enabled = true, gone }) {
  axios.get.mockImplementation(async (url) => {
    if (url === AGENT_URL) {
      return {
        data: {
          id: "agent-1",
          observability_provider: providerId,
          observability_enabled: enabled,
        },
      };
    }
    if (url === PROVIDER_URL) {
      if (gone) throw { result: "Observability provider not found." };
      return { data: { id: "prov-1", sync_health: health } };
    }
    if (String(url).includes("/api/capabilities/")) {
      return { data: { voice_provider_import_enabled: true } };
    }
    return { data: {} };
  });
}

const mount = () =>
  render(
    <Providers>
      <AgentConfigurationView agentDetails={RETELL_NO_KEY} />
    </Providers>,
  );

const readOf = (url) => [url, { signal: expect.any(AbortSignal) }];
const urlsRead = () => axios.get.mock.calls.map(([url]) => url);

beforeEach(() => {
  vi.clearAllMocks();
});

describe("provider connection health on the agent page", () => {
  it("warns that calls can't be imported, with the reason and next try", async () => {
    serve({ health: MISSING_KEY });
    mount();

    const alert = await screen.findByTestId("provider-health");
    expect(alert).toHaveTextContent("Can't import calls: API key missing.");
    expect(alert).toHaveTextContent("Next try at");
    expect(axios.get).toHaveBeenCalledWith(...readOf(PROVIDER_URL));
  });

  it("shows nothing once the connection is healthy again", async () => {
    serve({
      health: {
        status: "ok",
        last_error_code: null,
        last_error_at: null,
        consecutive_failures: 0,
        next_retry_at: null,
      },
    });
    mount();

    await screen.findByText("Enable Observability");
    await waitFor(() =>
      expect(axios.get).toHaveBeenCalledWith(...readOf(PROVIDER_URL)),
    );
    expect(screen.queryByTestId("provider-health")).not.toBeInTheDocument();
  });

  it("does not ask for provider health while observability is off", async () => {
    // A turned-off provider is never polled, so its recorded problem is stale.
    serve({ health: MISSING_KEY, enabled: false });
    mount();

    await screen.findByText("Enable Observability");
    await waitFor(() =>
      expect(axios.get).toHaveBeenCalledWith(...readOf(AGENT_URL)),
    );
    expect(urlsRead()).not.toContain(PROVIDER_URL);
    expect(screen.queryByTestId("provider-health")).not.toBeInTheDocument();
  });

  it("shows nothing when the linked provider can't be read", async () => {
    serve({ health: MISSING_KEY, gone: true });
    mount();

    await screen.findByText("Enable Observability");
    await waitFor(() =>
      expect(axios.get).toHaveBeenCalledWith(...readOf(PROVIDER_URL)),
    );
    expect(screen.queryByTestId("provider-health")).not.toBeInTheDocument();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("does not ask for provider health when no connection is linked", async () => {
    serve({ health: MISSING_KEY, providerId: null });
    mount();

    await screen.findByText("Enable Observability");
    await waitFor(() =>
      expect(axios.get).toHaveBeenCalledWith(...readOf(AGENT_URL)),
    );
    expect(urlsRead()).not.toContain(PROVIDER_URL);
    expect(screen.queryByTestId("provider-health")).not.toBeInTheDocument();
  });
});

describe("describeConfigurationHealth", () => {
  it("is null for a healthy connection", () => {
    expect(describeConfigurationHealth(null)).toBeNull();
    expect(describeConfigurationHealth(undefined)).toBeNull();
  });

  it.each([
    ["missing_api_key", "API key missing"],
    ["provider_mismatch", "the saved API key is for a different provider"],
    ["auth_failed", "the provider rejected the API key"],
    ["configuration_error", "the connection is not set up correctly"],
    ["sync_failed", "the last import failed"],
    ["something_new", "the last import failed"],
  ])("explains %s", (last_error_code, text) => {
    expect(
      describeConfigurationHealth({ ...MISSING_KEY, last_error_code }),
    ).toContain(text);
  });

  it("says when the next try is", () => {
    const now = new Date("2026-11-18T14:00:00+00:00");
    expect(describeConfigurationHealth(MISSING_KEY, now)).toMatch(
      /^Can't import calls: API key missing\. Next try at .*2099/,
    );
  });

  it("does not show a next try that has already passed", () => {
    const now = new Date("2100-01-01T00:00:00+00:00");
    expect(describeConfigurationHealth(MISSING_KEY, now)).toBe(
      "Can't import calls: API key missing. Trying again on the next import run.",
    );
  });

  it("leaves out the next try when it is missing or unreadable", () => {
    for (const next_retry_at of [undefined, null, "not a date"]) {
      expect(
        describeConfigurationHealth({ ...MISSING_KEY, next_retry_at }),
      ).toBe("Can't import calls: API key missing.");
    }
  });
});
