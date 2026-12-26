import { describe, it, expect } from "vitest";
import { requestBaseUrl } from "./gatewayEndpoint";

describe("requestBaseUrl loopback self-hosted handling", () => {
  it("returns the reported loopback URL when browser and gateway are both on loopback without publishedPort", () => {
    const res = requestBaseUrl("http://localhost:8090/v1", {
      hosted: false,
      deploymentModeConfirmed: true,
      publishedPort: "",
      location: { protocol: "http:", hostname: "localhost" },
    });
    expect(res).toEqual({ kind: "configured", url: "http://localhost:8090/v1" });
  });

  it("keeps the placeholder when a remote browser loads a self-hosted install without publishedPort", () => {
    const res = requestBaseUrl("http://localhost:8090/v1", {
      hosted: false,
      deploymentModeConfirmed: true,
      publishedPort: "",
      location: { protocol: "https:", hostname: "console.example.internal" },
    });
    expect(res.kind).toBe("placeholder");
  });
});
