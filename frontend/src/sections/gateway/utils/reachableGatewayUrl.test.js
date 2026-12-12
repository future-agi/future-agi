import { afterEach, describe, expect, it, vi } from "vitest";
import { reachableGatewayUrl, requestBaseUrl } from "./gatewayEndpoint";

const page = (href) => new URL(href);
const local = page("http://localhost:3100/dashboard/gateway");
const remote = page("http://203.0.113.7:3100/dashboard/gateway");

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("reachableGatewayUrl", () => {
  it("shows the public gateway URL trimmed whatever the page and port are", () => {
    expect(
      reachableGatewayUrl("https://gateway.example.com/v1/", {
        hosted: false,
        location: remote,
        publishedPort: "",
      }),
    ).toBe("https://gateway.example.com/v1");
  });

  it("never derives an address when a public URL is set, even with a published port", () => {
    const url = reachableGatewayUrl("https://gateway.example.com/v1", {
      hosted: false,
      location: local,
      publishedPort: "28090",
    });
    expect(url).toBe("https://gateway.example.com/v1");
    expect(url).not.toContain("28090");
    expect(url).not.toContain(":8090");
  });

  it("derives the published port on localhost from a reported loopback address", () => {
    expect(
      reachableGatewayUrl("http://localhost:8090/v1", {
        hosted: false,
        location: local,
        publishedPort: "28090",
      }),
    ).toBe("http://localhost:28090/v1");
  });

  it("derives the address from the browser host when the page is on another machine", () => {
    expect(
      reachableGatewayUrl("http://localhost:8090/v1", {
        hosted: false,
        location: remote,
        publishedPort: "28090",
      }),
    ).toBe("http://203.0.113.7:28090/v1");
  });

  it("derives the address from an in-cluster reported address", () => {
    expect(
      reachableGatewayUrl("http://agentcc-gateway:8080/v1", {
        hosted: false,
        location: remote,
        publishedPort: "28090",
      }),
    ).toBe("http://203.0.113.7:28090/v1");
  });

  it("keeps the reported address on a hosted deployment", () => {
    expect(
      reachableGatewayUrl("http://localhost:8090/v1", {
        hosted: true,
        location: remote,
        publishedPort: "28090",
      }),
    ).toBe("http://localhost:8090/v1");
  });

  it("keeps the reported address while the deployment mode is not yet confirmed", () => {
    expect(
      reachableGatewayUrl("http://localhost:8090/v1", {
        hosted: false,
        deploymentModeConfirmed: false,
        location: remote,
        publishedPort: "28090",
      }),
    ).toBe("http://localhost:8090/v1");
  });

  it("never puts the internal port on a remote page's host name when no port is published", () => {
    const url = reachableGatewayUrl("http://localhost:8090/v1", {
      hosted: false,
      location: new URL("http://console.example.com/"),
      publishedPort: "",
    });
    expect(url).not.toBe("http://console.example.com:8090/v1");
    expect(url).toBe("http://localhost:8090/v1");
  });

  it("keeps the reported address when no port is published and the page is on loopback", () => {
    expect(
      reachableGatewayUrl("http://agentcc-gateway:8080/v1", {
        hosted: false,
        location: local,
        publishedPort: "",
      }),
    ).toBe("http://agentcc-gateway:8080/v1");
  });

  it("returns an empty string when no address is reported", () => {
    expect(
      reachableGatewayUrl("", {
        hosted: false,
        location: local,
        publishedPort: "28090",
      }),
    ).toBe("");
  });

  it("reads the page address and the runtime config port when none are passed", () => {
    vi.stubGlobal("location", page("http://localhost:3100/dashboard/gateway"));
    vi.stubGlobal("__FUTURE_AGI_CONFIG__", { AGENTCC_GATEWAY_PORT: "28090" });
    expect(
      reachableGatewayUrl("http://localhost:8090/v1", { hosted: false }),
    ).toBe("http://localhost:28090/v1");
  });
});

describe("requestBaseUrl", () => {
  it("offers the derived address as configured on a confirmed self-hosted deployment", () => {
    expect(
      requestBaseUrl("http://localhost:8090/v1", {
        hosted: false,
        deploymentModeConfirmed: true,
        location: remote,
        publishedPort: "28090",
      }),
    ).toEqual({ kind: "configured", url: "http://203.0.113.7:28090/v1" });
  });

  it("offers the local install address as configured when browser host and published port match", () => {
    expect(
      requestBaseUrl("http://localhost:8090/v1", {
        hosted: false,
        deploymentModeConfirmed: true,
        location: local,
        publishedPort: "8090",
      }),
    ).toEqual({ kind: "configured", url: "http://localhost:8090/v1" });
  });

  it("offers the placeholder when nothing can be derived on a confirmed self-hosted deployment", () => {
    expect(
      requestBaseUrl("http://agentcc-gateway:8080/v1", {
        hosted: false,
        deploymentModeConfirmed: true,
        location: local,
        publishedPort: "",
      }),
    ).toEqual({ kind: "placeholder", url: "https://YOUR_GATEWAY_URL/v1" });
  });

  it("keeps the public URL as configured on a hosted deployment", () => {
    expect(
      requestBaseUrl("https://gateway.example.com/v1/", {
        hosted: true,
        deploymentModeConfirmed: true,
        location: local,
        publishedPort: "28090",
      }),
    ).toMatchObject({
      kind: "configured",
      url: "https://gateway.example.com/v1",
    });
  });

  it("is unavailable while the deployment mode is unconfirmed", () => {
    expect(
      requestBaseUrl("http://localhost:8090/v1", {
        deploymentModeConfirmed: false,
        location: remote,
        publishedPort: "28090",
      }).kind,
    ).toBe("unavailable");
  });
});
