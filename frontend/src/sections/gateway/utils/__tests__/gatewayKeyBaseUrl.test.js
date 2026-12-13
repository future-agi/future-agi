import { describe, it, expect } from "vitest";
import {
  PLACEHOLDER_GATEWAY_BASE_URL,
  PLACEHOLDER_GATEWAY_BASE_URL_NOTE,
  resolveGatewayKeyBaseUrl,
} from "../gatewayKeyBaseUrl";

describe("resolveGatewayKeyBaseUrl", () => {
  it("treats loopback gateway URL as configured on a self-hosted local install", () => {
    const res = resolveGatewayKeyBaseUrl("http://localhost:8090", {
      hosted: false,
      pageHostname: "localhost",
    });
    expect(res).toEqual({
      kind: "configured",
      url: "http://localhost:8090/v1",
      note: null,
    });
  });

  it("treats 127.0.0.1 gateway URL as configured when console is served from 127.0.0.1", () => {
    const res = resolveGatewayKeyBaseUrl("http://127.0.0.1:8090/v1", {
      hosted: false,
      pageHostname: "127.0.0.1",
    });
    expect(res).toEqual({
      kind: "configured",
      url: "http://127.0.0.1:8090/v1",
      note: null,
    });
  });

  it("keeps placeholder naming AGENTCC_GATEWAY_PUBLIC_URL when console is remote and gateway is loopback", () => {
    const res = resolveGatewayKeyBaseUrl("http://localhost:8090", {
      hosted: false,
      pageHostname: "console.example.com",
    });
    expect(res.kind).toBe("placeholder");
    expect(res.url).toBe(PLACEHOLDER_GATEWAY_BASE_URL);
    expect(res.note).toContain("AGENTCC_GATEWAY_PUBLIC_URL");
    expect(res.note).toBe(PLACEHOLDER_GATEWAY_BASE_URL_NOTE);
  });

  it("uses configured public gateway URL directly", () => {
    const res = resolveGatewayKeyBaseUrl("https://gw.example.com", {
      hosted: false,
      pageHostname: "console.example.com",
    });
    expect(res).toEqual({
      kind: "configured",
      url: "https://gw.example.com/v1",
      note: null,
    });
  });
});
