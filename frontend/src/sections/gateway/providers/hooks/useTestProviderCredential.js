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

// The limit counts the tests of the whole organization, so a refused one says
// nothing about the provider.
export const isProviderTestLimit = (err) =>
  (err?.statusCode ?? err?.response?.status) === 429;

export function formatProviderTestError(err) {
  // src/utils/axios hands on the body of an answer beside its status. Without a
  // status there was no answer, and the message is the browser's own.
  const data = err?.response?.data ?? (err?.statusCode ? err : undefined);
  const candidate = data?.result ?? data?.message ?? data?.detail;
  if (isProviderTestLimit(err)) {
    // A page on another address than the server may not read the header with the
    // seconds, but they stand in the server's sentence too.
    const seconds =
      Number(err.retryAfterSeconds) ||
      Number(/available in (\d+) second/.exec(candidate)?.[1]);
    if (seconds > 0)
      return `Too many connection tests in a minute. Try again in ${seconds} ${
        seconds === 1 ? "second" : "seconds"
      }.`;
  }
  return typeof candidate === "string" && candidate
    ? candidate
    : PROVIDER_TEST_FAILED_MESSAGE;
}

/** "49ms", and from a second on "15.1 s": the status column is narrow. */
export const formatTestTime = (ms) =>
  ms < 1000 ? `${ms}ms` : `${Number((ms / 1000).toFixed(1))} s`;

export function summarizeProviderRowTestResult(result, ms) {
  const detail = formatProviderTestResult(result);
  if (result?.outcome === "connected") {
    return {
      ok: true,
      label: `Connected · ${formatTestTime(ms)}`,
      detail: result.message || "Connected.",
      snackbar: `Connected (${formatTestTime(ms)})`,
      variant: "success",
    };
  }
  if (result?.outcome === "refused") {
    return {
      ok: false,
      label: `Refused · ${formatTestTime(ms)}`,
      detail,
      snackbar: detail,
      variant: "error",
    };
  }
  if (result?.outcome === "timeout") {
    return {
      ok: false,
      label: `Timed out · ${formatTestTime(ms)}`,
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
    label: `Check failed · ${formatTestTime(ms)}`,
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
