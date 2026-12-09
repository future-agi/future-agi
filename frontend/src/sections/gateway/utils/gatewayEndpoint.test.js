// The gateway Endpoint the console shows: the configured public gateway URL
// when one is set, else an address worked out from the page the browser is
// on and the gateway's published port, never the backend's loopback default.
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  DERIVED_ENDPOINT_NOTE,
  gatewayEndpoint,
  gatewayPublishedPort,
} from "./gatewayEndpoint";

const SELF_HOSTED = { hosted: false, deploymentModeConfirmed: true };
// What the backend reports when no public gateway URL is configured: its
// host-side default, on the machine the console runs on.
const BACKEND_DEFAULT = "http://localhost:8090/v1";

const page = (href) => new URL(href);

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("gatewayEndpoint: a configured public gateway URL", () => {
  it.each([
    ["https://gateway.example.com/v1/", "https://gateway.example.com/v1"],
    ["https://gateway.example.com/v1", "https://gateway.example.com/v1"],
    ["https://gw.example.com:9443/v1//", "https://gw.example.com:9443/v1"],
  ])("shows %s verbatim, without its trailing slash", (baseUrl, shown) => {
    const endpoint = gatewayEndpoint(baseUrl, {
      ...SELF_HOSTED,
      location: page("http://localhost:3100/dashboard/gateway"),
      publishedPort: "28090",
    });
    expect(endpoint).toEqual({
      kind: "configured",
      url: shown,
      configured: true,
      asReported: false,
      derived: false,
    });
  });

  it("keeps a hosted public URL as it is, whatever the page address", () => {
    const endpoint = gatewayEndpoint("https://gateway.futureagi.com/v1/", {
      hosted: true,
      deploymentModeConfirmed: true,
      location: page("https://app.futureagi.com/dashboard/gateway"),
      publishedPort: "28090",
    });
    expect(endpoint.url).toBe("https://gateway.futureagi.com/v1");
    expect(endpoint.derived).toBe(false);
  });
});

describe("gatewayEndpoint: no public gateway URL configured", () => {
  it("derives the address from the page and the gateway's published port", () => {
    const endpoint = gatewayEndpoint(BACKEND_DEFAULT, {
      ...SELF_HOSTED,
      location: page("http://localhost:3100/dashboard/gateway/overview"),
      publishedPort: "28090",
    });
    expect(endpoint).toEqual({
      kind: "derived",
      url: "http://localhost:28090/v1",
      configured: true,
      asReported: false,
      derived: true,
    });
    expect(endpoint.url).not.toMatch(/:8090\b/);
  });

  it("uses the page's own protocol and host name, so another machine is given an address it can reach", () => {
    const endpoint = gatewayEndpoint(BACKEND_DEFAULT, {
      ...SELF_HOSTED,
      location: page("https://192.0.2.15:3100/dashboard/gateway"),
      publishedPort: "28090",
    });
    expect(endpoint.url).toBe("https://192.0.2.15:28090/v1");
    expect(endpoint.url).not.toMatch(/localhost|:8090\b/);
  });

  it("replaces an in-cluster address once the published port is known", () => {
    const endpoint = gatewayEndpoint("http://agentcc-gateway:8080/v1", {
      ...SELF_HOSTED,
      location: page("http://console.lan:3000/"),
      publishedPort: "28090",
    });
    expect(endpoint.url).toBe("http://console.lan:28090/v1");
    expect(endpoint.derived).toBe(true);
  });

  it("reads the page address from window.location and the published port from the runtime config", () => {
    vi.stubGlobal(
      "location",
      page("http://203.0.113.7:3100/dashboard/gateway/settings"),
    );
    vi.stubGlobal("__FUTURE_AGI_CONFIG__", { AGENTCC_GATEWAY_PORT: "28090" });
    expect(gatewayPublishedPort()).toBe("28090");
    const endpoint = gatewayEndpoint(BACKEND_DEFAULT, SELF_HOSTED);
    expect(endpoint.url).toBe("http://203.0.113.7:28090/v1");
    expect(endpoint.url).not.toMatch(/localhost|:8090\b/);
  });

  it("without a published port, never moves the internal port onto a remote page's host name", () => {
    const endpoint = gatewayEndpoint(BACKEND_DEFAULT, {
      ...SELF_HOSTED,
      location: page("http://console.example.com/"),
      publishedPort: "",
    });
    expect(endpoint.url).not.toBe("http://console.example.com:8090/v1");
    expect(endpoint).toMatchObject({
      url: BACKEND_DEFAULT,
      asReported: true,
      derived: false,
    });
  });

  it("says the address is the reported one when deriving changes nothing", () => {
    const endpoint = gatewayEndpoint("http://localhost:28090/v1/", {
      ...SELF_HOSTED,
      location: page("http://localhost:3100/"),
      publishedPort: "",
    });
    expect(endpoint).toMatchObject({
      url: "http://localhost:28090/v1",
      asReported: true,
      derived: false,
    });
  });

  it("ignores a published port that is not a port number", () => {
    vi.stubGlobal("__FUTURE_AGI_CONFIG__", { AGENTCC_GATEWAY_PORT: "90000" });
    expect(gatewayPublishedPort()).toBe("");
    vi.stubGlobal("__FUTURE_AGI_CONFIG__", { AGENTCC_GATEWAY_PORT: "" });
    expect(gatewayPublishedPort()).toBe("");
  });

  it("does not derive an address on a hosted or unconfirmed deployment", () => {
    const options = {
      location: page("http://localhost:3100/"),
      publishedPort: "28090",
    };
    for (const mode of [
      { hosted: true, deploymentModeConfirmed: true },
      { hosted: false, deploymentModeConfirmed: false },
    ]) {
      const endpoint = gatewayEndpoint(BACKEND_DEFAULT, {
        ...mode,
        ...options,
      });
      expect(endpoint.derived).toBe(false);
      expect(endpoint.url).toBe("https://YOUR_GATEWAY_URL/v1");
    }
  });

  it("explains a derived address", () => {
    expect(DERIVED_ENDPOINT_NOTE).toMatch(/this page's address/);
  });
});
