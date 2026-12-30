import { AxiosError, AxiosHeaders } from "axios";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

vi.mock("src/api/contracts/openapi-contract-lazy", () => ({
  checkRequestContract: (config) => config,
  checkResponseContract: (response) => Promise.resolve(response),
}));

import { bootstrapCurrentUser } from "src/auth/bootstrap-current-user";
import axios, { endpoints } from "src/utils/axios";

import { adoptRefreshCookie, setRememberMe } from "../utils";

// The real client: the access token has expired, and the limit refuses its
// renewal.

const adapter = axios.defaults.adapter;
let limited;

function answer(config, status, data, headers = {}) {
  const response = {
    config,
    status,
    data,
    headers: new AxiosHeaders(headers),
    request: {},
  };
  if (status < 400) return Promise.resolve(response);
  return Promise.reject(
    new AxiosError("refused", undefined, config, response.request, response),
  );
}

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
  localStorage.setItem("accessToken", "expired-access");
  setRememberMe(true);
  adoptRefreshCookie();
  limited = true;
  axios.defaults.adapter = vi.fn((config) => {
    if (config.url === endpoints.auth.refreshToken) {
      return limited
        ? answer(config, 429, { status: false }, { "retry-after": "12" })
        : answer(config, 200, { access: "renewed-access" });
    }
    return config.headers.Authorization === "Bearer renewed-access"
      ? answer(config, 200, { id: "user-1" })
      : answer(config, 401, { detail: "Token expired" });
  });
});
afterEach(() => {
  axios.defaults.adapter = adapter;
  localStorage.clear();
});

it("keeps the session when the renewal gets the 429, and reads the user at the next try", async () => {
  await expect(bootstrapCurrentUser("expired-access")).rejects.toMatchObject({
    statusCode: 429,
    retryAfterSeconds: 12,
  });
  expect(localStorage.getItem("accessToken")).toBe("expired-access");

  limited = false;
  await expect(bootstrapCurrentUser("expired-access")).resolves.toEqual({
    user: { id: "user-1" },
    accessToken: "renewed-access",
  });
});
