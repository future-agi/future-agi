import { useMutation } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

export const PROVIDER_TEST_FAILED_MESSAGE = "Could not test the connection.";
export const PROVIDER_TEST_TIMEOUT_MS = 30000;

export function formatProviderTestResult(result) {
  const message = result?.message || "";
  if (result?.outcome === "connected") return "Connected";
  if (result?.outcome === "refused") return `Refused: ${message}`;
  if (result?.outcome === "timeout") return `Timed out: ${message}`;
  return message || PROVIDER_TEST_FAILED_MESSAGE;
}

export function formatProviderTestError(err) {
  const data = err?.response?.data;
  const candidate = data?.result ?? data?.message ?? data?.detail;
  return typeof candidate === "string" && candidate
    ? candidate
    : PROVIDER_TEST_FAILED_MESSAGE;
}

export function summarizeProviderRowTestResult(result, ms) {
  const detail = formatProviderTestResult(result);
  if (result?.outcome === "connected") {
    return {
      ok: true,
      label: `Connected · ${ms}ms`,
      detail: result.message || "Connected.",
      snackbar: `Connected (${ms}ms)`,
      variant: "success",
    };
  }
  if (result?.outcome === "refused") {
    return {
      ok: false,
      label: `Refused · ${ms}ms`,
      detail,
      snackbar: detail,
      variant: "error",
    };
  }
  if (result?.outcome === "timeout") {
    return {
      ok: false,
      label: `Timed out · ${ms}ms`,
      detail,
      snackbar: detail,
      variant: "warning",
    };
  }
  if (result?.outcome === "not_tested") {
    return {
      ok: false,
      label: "Not tested",
      detail,
      snackbar: detail,
      variant: "info",
    };
  }
  return {
    ok: false,
    label: `Check failed · ${ms}ms`,
    detail,
    snackbar: detail,
    variant: "warning",
  };
}

export function useTestProviderCredential() {
  return useMutation({
    mutationFn: async (credentialId) => {
      // The endpoint takes no input, but its OpenAPI contract requires an
      // empty JSON object; the server probe waits up to 15 s, so the client
      // waits longer than that.
      const { data } = await axios.post(
        endpoints.gateway.providerCredentialTest(credentialId),
        {},
        { timeout: PROVIDER_TEST_TIMEOUT_MS },
      );
      return data?.result;
    },
    meta: { errorHandled: true },
  });
}
