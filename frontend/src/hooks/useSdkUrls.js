/**
 * Where an SDK outside the stack sends API calls (FI_BASE_URL) and spans
 * (FI_TRACES_URL) on this install: the one source for every SDK hint built in
 * the browser.
 *
 * The server owns the answer (FI_API_PUBLIC_URL and FI_COLLECTOR_PUBLIC_URL)
 * and hands it out on /api/deployment-info/, which needs no sign-in, so the
 * first run screen can show it too. Read through the same React Query entry as
 * useDeploymentMode: one fetch, shared.
 *
 * Null on Future AGI Cloud, where the SDK defaults are right, and until the
 * server has said: a hint then leaves the URL lines out rather than guess a
 * host.
 *
 * Usage:
 *   const sdkUrls = useSdkUrls(); // { apiUrl, tracesUrl } or null
 */

import { useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import { deploymentInfoQueryOptions } from "./useDeploymentMode";

const withoutTrailingSlash = (url) =>
  typeof url === "string" ? url.trim().replace(/\/+$/, "") : "";

// The `sdk_urls` field of a deployment-info result when an API URL is set,
// else null. `tracesUrl` may be empty on non-production Cloud installs where the
// collector still has its localhost default.
export function sdkUrlsFrom(info) {
  const apiUrl = withoutTrailingSlash(info?.sdk_urls?.api_url);
  const tracesUrl = withoutTrailingSlash(info?.sdk_urls?.traces_url);
  if (!apiUrl) return null;
  return { apiUrl, tracesUrl };
}

export function useSdkUrls() {
  const { data } = useQuery(deploymentInfoQueryOptions());
  return useMemo(() => sdkUrlsFrom(data), [data]);
}
