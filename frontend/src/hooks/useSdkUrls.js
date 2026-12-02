/**
 * The URLs an SDK outside the stack sets, as the backend gives signed-in
 * users (the `sdk_urls` of /tracer/project/project_sdk_code/, the same values
 * as the in-app SDK snippet): `apiUrl` for FI_BASE_URL and `tracesUrl` for
 * FI_TRACES_URL.
 *
 * Both are null on Future AGI Cloud, where the SDK defaults apply, while the
 * fetch is in flight, and when `enabled` is false (before sign-in: the API
 * URL can name an internal host, so it is never fetched anonymously, and a
 * cached answer is not handed out either).
 *
 * `isLoading` and `isError` say why they are null while enabled, so a caller
 * can hold its snippet or note the missing URLs instead of silently showing
 * the Cloud defaults. Both are false when `enabled` is false.
 *
 * Usage:
 *   const { apiUrl, tracesUrl } = useSdkUrls({ enabled: authenticated });
 */

import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";

const cleanUrl = (url) =>
  typeof url === "string" && url.trim() ? url.trim().replace(/\/+$/, "") : null;

export function useSdkUrls({ enabled = true } = {}) {
  const { data, isLoading, isError } = useQuery({
    queryKey: ["tracer", "sdk-urls"],
    queryFn: () =>
      axios.get(endpoints.project.getCodeBlockTracer, {
        params: { project_type: "observe" },
      }),
    select: (res) => res.data?.result?.sdk_urls ?? null,
    enabled,
    staleTime: Infinity,
    retry: 1,
  });

  const urls = enabled ? data : null;
  return {
    isLoading: enabled && isLoading,
    isError: enabled && isError,
    apiUrl: cleanUrl(urls?.fi_base_url),
    tracesUrl: cleanUrl(urls?.fi_traces_url),
  };
}
