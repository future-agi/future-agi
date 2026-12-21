import { describe, it, expect, beforeEach, vi } from "vitest";
import PropTypes from "prop-types";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

// Mock only the axios default instance; keep the real `endpoints` so the URL
// is the genuine one.
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { get: vi.fn() } };
});

const axiosMod = await import("src/utils/axios");
const axios = axiosMod.default;
const { endpoints } = axiosMod;
const { useSdkUrls, sdkUrlsFrom } = await import("../useSdkUrls");
const { useDeploymentMode } = await import("../useDeploymentMode");

const SELF_HOSTED = {
  mode: "oss",
  host_update_status: false,
  sdk_urls: {
    api_url: "https://fi.acme.test",
    traces_url: "https://otlp.acme.test",
  },
};
const CLOUD = { mode: "cloud", host_update_status: false, sdk_urls: null };

const respond = (result) =>
  axios.get.mockResolvedValue({ data: { status: true, result }, status: 200 });

const makeWrapper = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const Wrapper = ({ children }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  Wrapper.propTypes = { children: PropTypes.node };
  return Wrapper;
};

beforeEach(() => {
  axios.get.mockReset();
});

describe("sdkUrlsFrom", () => {
  it("reads the server's pair", () => {
    expect(sdkUrlsFrom(SELF_HOSTED)).toEqual({
      apiUrl: "https://fi.acme.test",
      tracesUrl: "https://otlp.acme.test",
    });
  });

  it("drops trailing slashes and whitespace", () => {
    expect(
      sdkUrlsFrom({
        sdk_urls: {
          api_url: " https://fi.acme.test/ ",
          traces_url: "https://otlp.acme.test//",
        },
      }),
    ).toEqual({
      apiUrl: "https://fi.acme.test",
      tracesUrl: "https://otlp.acme.test",
    });
  });

  it("keeps apiUrl when traces_url is empty, as on DEV Cloud without a public collector", () => {
    expect(
      sdkUrlsFrom({
        mode: "cloud",
        sdk_urls: { api_url: "https://dev.api.futureagi.com/", traces_url: "" },
      }),
    ).toEqual({
      apiUrl: "https://dev.api.futureagi.com",
      tracesUrl: "",
    });
    expect(
      sdkUrlsFrom({ sdk_urls: { api_url: "https://fi.acme.test" } }),
    ).toEqual({
      apiUrl: "https://fi.acme.test",
      tracesUrl: "",
    });
  });

  // A hint then leaves the URL lines out rather than guess a host.
  it.each([
    ["no answer yet", undefined],
    ["Future AGI Cloud", CLOUD],
    ["a server that predates the field", { mode: "oss" }],
    ["a blank API URL", { sdk_urls: { api_url: " / ", traces_url: "x" } }],
  ])("is null for %s", (_, info) => {
    expect(sdkUrlsFrom(info)).toBeNull();
  });
});

describe("useSdkUrls", () => {
  it("hands out the install's API and collector from deployment-info", async () => {
    respond(SELF_HOSTED);
    const { result } = renderHook(() => useSdkUrls(), {
      wrapper: makeWrapper(),
    });

    await waitFor(() =>
      expect(result.current).toEqual({
        apiUrl: "https://fi.acme.test",
        tracesUrl: "https://otlp.acme.test",
      }),
    );
    expect(axios.get).toHaveBeenCalledWith(
      endpoints.settings.v2.deploymentInfo,
    );
  });

  it("is null until the server answers", () => {
    axios.get.mockReturnValue(new Promise(() => {}));
    const { result } = renderHook(() => useSdkUrls(), {
      wrapper: makeWrapper(),
    });

    expect(result.current).toBeNull();
  });

  it("is null on Future AGI Cloud", async () => {
    respond(CLOUD);
    const { result } = renderHook(
      () => ({ deployment: useDeploymentMode(), sdkUrls: useSdkUrls() }),
      { wrapper: makeWrapper() },
    );

    await waitFor(() => expect(result.current.deployment.isCloud).toBe(true));
    expect(result.current.sdkUrls).toBeNull();
  });

  // The URLs ride on the deployment mode's response: one read for both.
  it("shares one fetch with useDeploymentMode", async () => {
    respond(SELF_HOSTED);
    const { result } = renderHook(
      () => ({ deployment: useDeploymentMode(), sdkUrls: useSdkUrls() }),
      { wrapper: makeWrapper() },
    );

    await waitFor(() => expect(result.current.sdkUrls).not.toBeNull());
    expect(result.current.deployment.isOSS).toBe(true);
    expect(axios.get).toHaveBeenCalledTimes(1);
  });
});
