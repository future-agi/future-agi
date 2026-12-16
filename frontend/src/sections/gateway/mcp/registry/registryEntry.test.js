import { afterEach, describe, expect, it } from "vitest";

import axiosInstance, { endpoints } from "src/utils/axios";

import {
  EMPTY_FORM,
  URL_ERROR,
  URL_QUERY_ERROR,
  URL_USERINFO_ERROR,
  serverFieldErrors,
  validate,
} from "./registryEntry";

// The API's 400 for a refused remote URL (agentcc/views/mcp_registry.py), as
// the contract's error example gives it.
const REFUSED_URL = {
  status: false,
  type: "validation_error",
  code: "invalid",
  detail:
    "remote_url: Enter an absolute HTTP or HTTPS URL with a host and no userinfo.",
  message:
    "remote_url: Enter an absolute HTTP or HTTPS URL with a host and no userinfo.",
  attr: "remote_url",
  details: {
    remote_url: [
      "Enter an absolute HTTP or HTTPS URL with a host and no userinfo.",
    ],
  },
};

const originalAdapter = axiosInstance.defaults.adapter;
afterEach(() => {
  axiosInstance.defaults.adapter = originalAdapter;
});

describe("serverFieldErrors", () => {
  it("reads the field messages of an error the app's axios rejects with", async () => {
    // The response interceptor in src/utils/axios.js turns the axios error
    // into the response body plus statusCode: what the dialog catches.
    axiosInstance.defaults.adapter = async (config) =>
      Promise.reject(
        Object.assign(new Error("Request failed with status code 400"), {
          config,
          response: {
            status: 400,
            statusText: "Bad Request",
            headers: {},
            config,
            data: REFUSED_URL,
          },
        }),
      );
    let caught;
    try {
      await axiosInstance.post(endpoints.gateway.mcpRegistry, {
        name: "io.github.acme/maps",
        version: "1.0.0",
        description: "",
        remote_url: "https://mcp.acme.com/maps",
        transport: "streamable-http",
        review_status: "approved",
      });
    } catch (err) {
      caught = err;
    }
    expect(caught?.statusCode).toBe(400);
    expect(serverFieldErrors(caught)).toEqual({
      remote_url:
        "Enter an absolute HTTP or HTTPS URL with a host and no userinfo.",
    });
  });

  it("still reads a raw axios error's response body", () => {
    expect(
      serverFieldErrors({ response: { status: 400, data: REFUSED_URL } }),
    ).toEqual({
      remote_url:
        "Enter an absolute HTTP or HTTPS URL with a host and no userinfo.",
    });
  });

  it("finds no field message in an error without details", () => {
    expect(serverFieldErrors({ statusCode: 409, message: "taken" })).toEqual(
      {},
    );
    expect(serverFieldErrors(undefined)).toEqual({});
  });
});

describe("validate remote_url", () => {
  const withUrl = (remote_url) =>
    validate({
      ...EMPTY_FORM,
      name: "io.github.acme/maps",
      version: "1.0.0",
      remote_url,
    });

  // The API checks the literal value before parsing it: any whitespace, a
  // control character or a backslash is refused, even where the browser's URL
  // parser would quietly encode or drop it.
  it.each([
    ["a space in the path", "https://mcp.acme.com/a b"],
    ["a backslash", "https://mcp.acme.com\\tools"],
    ["a tab", "https://mcp.acme.com/\ttab"],
    ["a newline", "https://mcp.acme.com/\nmcp"],
    ["a DEL character", "https://mcp.acme.com/\u007fmcp"],
    ["a NUL character", "https://mcp.acme.com/\u0000mcp"],
    ["a non-breaking space", "https://mcp.acme.com/a\u00a0b"],
    ["a next-line character", "https://mcp.acme.com/a\u0085b"],
  ])("refuses %s, as the API does", (_, value) => {
    expect(withUrl(value)).toEqual({ remote_url: URL_ERROR });
  });

  it.each([
    ["a query", "https://mcp.acme.com/mcp?token=abc", URL_QUERY_ERROR],
    ["an empty query", "https://mcp.acme.com/mcp?", URL_QUERY_ERROR],
    ["a fragment", "https://mcp.acme.com/mcp#tools", URL_QUERY_ERROR],
    ["an empty user name", "https://@mcp.acme.com/mcp", URL_USERINFO_ERROR],
    ["a user name", "https://bot@mcp.acme.com/mcp", URL_USERINFO_ERROR],
  ])("refuses %s, as the API does", (_, value, message) => {
    expect(withUrl(value)).toEqual({ remote_url: message });
  });

  it.each([
    "https://mcp.acme.com/mcp",
    "http://localhost:8080/mcp",
    "https://mcp.acme.com/users/@me/mcp",
  ])("accepts %s", (value) => {
    expect(withUrl(value)).toEqual({});
  });

  it("trims the value before checking it, as the dialog sends it trimmed", () => {
    expect(withUrl("  https://mcp.acme.com/mcp  ")).toEqual({});
  });
});
