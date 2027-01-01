import React from "react";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const capability = { allowed: true, isLoading: false };
const keys = { data: [], isLoading: false, isError: false };
const deployment = { isCloud: true, isSuccess: true, isLoading: false };
const httpGet = vi.hoisted(() => vi.fn());

vi.mock("src/utils/axios", () => ({
  default: { get: httpGet, post: vi.fn() },
  readQuery: vi.fn(),
  endpoints: {
    project: {},
    develop: { eval: {}, apiKey: {}, modelList: "/model-hub/api/models_list/" },
  },
}));
vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: { JEV_MODELS: "jev_models" },
  useFeatureAllowed: () => capability,
}));
vi.mock("src/api/model/api-keys", () => ({
  useApiKeysStatus: () => keys,
}));
vi.mock("src/hooks/useDeploymentMode", () => ({
  useDeploymentMode: () => deployment,
}));

import { useJevAvailability } from "../useJevAvailability";

const createWrapper = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  function Wrapper({ children }) {
    return React.createElement(QueryClientProvider, { client }, children);
  }
  Wrapper.propTypes = { children: PropTypes.node };
  return { Wrapper, client };
};

const decisionRow = (connections) => ({
  model_name: "typesafe/jev-latest",
  label: "Jev latest",
  author: "TypeSafe",
  version: "latest",
  question_types: ["noul", "choice", "score"],
  min_choices: 1,
  max_choices: 255,
  max_state_bytes: 120000,
  notice: "Text and JSON inputs only.",
  unavailable_reason: null,
  type: "decision",
  connections,
});

describe("useJevAvailability", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    capability.allowed = true;
    capability.isLoading = false;
    keys.data = [];
    keys.isLoading = false;
    keys.isError = false;
    deployment.isCloud = true;
    deployment.isSuccess = true;
    deployment.isLoading = false;
  });

  it("is locked when the Cloud plan has no Jev", () => {
    capability.allowed = false;
    const { result } = renderHook(() => useJevAvailability());
    expect(result.current.available).toBe(false);
    expect(result.current.mode).toBe("unavailable");
    expect(result.current.reason).toMatch(/isn't available in this workspace/);
    expect(result.current.settingsPath).toBeUndefined();
  });

  // Jev is in every self-hosted edition (Community included): only the key
  // counts there, even if the capability reads as denied.
  it("never shows the plan message when self-hosted", () => {
    deployment.isCloud = false;
    capability.allowed = false;
    const { result } = renderHook(() => useJevAvailability());
    expect(result.current.available).toBe(false);
    expect(result.current.mode).toBe("unavailable");
    expect(result.current.reason).toMatch(/TypeSafe key/);
    expect(result.current.settingsPath).toBe(
      "/dashboard/settings/ai-providers?provider=typesafe",
    );

    keys.data = [{ provider: "typesafe", hasKey: true }];
    const { result: withKey } = renderHook(() => useJevAvailability());
    expect(withKey.current).toMatchObject({
      available: true,
      mode: "byok",
      payer: "own_provider_key",
      reason: null,
    });
  });

  it("asks for the organization's TypeSafe key", () => {
    keys.data = [{ provider: "openai", hasKey: true }];
    const { result } = renderHook(() => useJevAvailability());
    expect(result.current.available).toBe(false);
    expect(result.current.mode).toBe("unavailable");
    expect(result.current.reason).toMatch(/TypeSafe key/);
    expect(result.current.settingsPath).toBe(
      "/dashboard/settings/ai-providers?provider=typesafe",
    );
  });

  it("is available with the capability and a saved key", () => {
    keys.data = [{ provider: "typesafe", hasKey: true }];
    const { result } = renderHook(() => useJevAvailability());
    expect(result.current).toMatchObject({
      available: true,
      mode: "byok",
      payer: "own_provider_key",
      reason: null,
    });
  });

  it("falls back to managed Future AGI credits on Cloud when native Jev is managed-eligible", async () => {
    httpGet.mockResolvedValue({
      data: {
        count: 1,
        results: [
          decisionRow([
            {
              model_name: "jev-latest",
              provider: "typesafe",
              label: "TypeSafe",
              is_available: true,
              credential_mode: "managed",
              payer: "future_agi_credits",
            },
          ]),
        ],
      },
    });
    const { Wrapper, client } = createWrapper();
    const { result, unmount } = renderHook(() => useJevAvailability(), {
      wrapper: Wrapper,
    });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current).toMatchObject({
      available: true,
      mode: "managed",
      payer: "future_agi_credits",
      reason: null,
      settingsPath: "/dashboard/settings/ai-providers?provider=typesafe",
    });
    unmount();
    client.clear();
  });

  it("prefers BYOK immediately when a TypeSafe key is saved without querying managed eligibility", () => {
    keys.data = [{ provider: "typesafe", hasKey: true }];
    const { Wrapper, client } = createWrapper();
    const { result, unmount } = renderHook(() => useJevAvailability(), {
      wrapper: Wrapper,
    });
    expect(result.current).toMatchObject({
      available: true,
      mode: "byok",
      payer: "own_provider_key",
      isLoading: false,
      reason: null,
    });
    expect(httpGet).not.toHaveBeenCalled();
    unmount();
    client.clear();
  });

  it("stays unavailable when Cloud managed eligibility is unavailable or fails", async () => {
    httpGet.mockResolvedValue({
      data: {
        count: 1,
        results: [
          decisionRow([
            {
              model_name: "jev-latest",
              provider: "typesafe",
              label: "TypeSafe",
              is_available: false,
              credential_mode: "unavailable",
              payer: null,
            },
          ]),
        ],
      },
    });
    const { Wrapper, client } = createWrapper();
    const { result, unmount } = renderHook(() => useJevAvailability(), {
      wrapper: Wrapper,
    });
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current).toMatchObject({
      available: false,
      mode: "unavailable",
      payer: null,
      settingsPath: "/dashboard/settings/ai-providers?provider=typesafe",
    });
    expect(result.current.reason).toMatch(/TypeSafe key/);
    unmount();
    client.clear();
  });

  it("never falls back to managed credits on self-hosted deployments", () => {
    deployment.isCloud = false;
    const { Wrapper, client } = createWrapper();
    const { result, unmount } = renderHook(() => useJevAvailability(), {
      wrapper: Wrapper,
    });
    expect(result.current).toMatchObject({
      available: false,
      mode: "unavailable",
      payer: null,
    });
    expect(httpGet).not.toHaveBeenCalled();
    unmount();
    client.clear();
  });
});
