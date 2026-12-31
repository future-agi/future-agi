// The trace collector address this install already publishes, for
// run_and_upload.py. It is the address the Observe and Prototype setup
// snippets set as FI_TRACES_URL (GET /tracer/project/project_sdk_code/, keys):
// the server fills it from FI_COLLECTOR_PUBLIC_URL off Future AGI Cloud and
// keeps the YOUR_FI_TRACES_URL placeholder (collector_url_missing) when the
// install has not published one. FI_BASE_URL in those snippets is the API
// address, never read here; only an older cached server, which sets the
// collector as FI_BASE_URL and has no FI_TRACES_URL line, is read from that
// line. The API address the frontend calls is used only on Future AGI Cloud, and
// only for the hosts in CLOUD_SPAN_HOSTS: it does not serve spans on a
// self-hosted install.
import { useContext, useState } from "react";
import {
  QueryClient,
  QueryClientContext,
  useQuery,
} from "@tanstack/react-query";
import { FI_BASE_URL } from "src/sections/common/commands/apiBase";
import axios, { endpoints } from "src/utils/axios";

// Its own key under the setup page's: this read stays quiet when it fails
// (the panel then says to set FI_TRACES_URL), the setup page's does not.
export const SDK_CODE_QUERY_KEY = [
  "project-sdk-code",
  "experiment",
  "collector",
];

const PY_TRACES_URL_LINE = /os\.environ\["FI_TRACES_URL"\]\s*=\s*"([^"\n]*)"/;
const PY_BASE_URL_LINE = /os\.environ\["FI_BASE_URL"\]\s*=\s*"([^"\n]*)"/;

// Cloud API addresses that also take spans at /tracer/v1/traces: this one is the
// SDKs' default. Add another only after a test span has arrived through it: on
// an address that takes none, every uploaded row would name a missing trace.
const CLOUD_SPAN_HOSTS = new Set(["https://api.futureagi.com"]);

/**
 * The collector URL in a project_sdk_code result, or "" when the install
 * has not published one (missing, placeholder, no address line, a Cloud host
 * not known to take spans). python.js still checks it is a plain http(s) origin
 * before baking it in.
 * @param {object | undefined} result
 * @param {string} [apiBase] the API address this web app calls
 * @returns {string}
 */
export function collectorUrlFromSdkCode(result, apiBase = FI_BASE_URL) {
  if (!result || result.collector_url_missing) return "";
  // Only Cloud answers null: it hands out no address of its own.
  if (result.sdk_urls === null)
    return CLOUD_SPAN_HOSTS.has(apiBase) ? apiBase : "";
  const keys = result.keys?.Python;
  if (typeof keys !== "string") return "";
  const line = keys.match(PY_TRACES_URL_LINE) ?? keys.match(PY_BASE_URL_LINE);
  const url = line?.[1]?.trim() ?? "";
  return url.startsWith("YOUR_") ? "" : url;
}

/** The install's published collector URL, "" until known or when none. */
// Without a QueryClientProvider above the panel (a bare render), nothing is
// read: the hook runs against an idle client of its own and returns "", so
// the script takes the skip-line path instead of the panel crashing.
export function useInstallCollectorUrl() {
  const providedClient = useContext(QueryClientContext);
  const [idleClient] = useState(() => new QueryClient());
  const client = providedClient ?? idleClient;
  const { data } = useQuery(
    {
      queryKey: SDK_CODE_QUERY_KEY,
      queryFn: () =>
        axios.get(endpoints.project.getCodeBlockTracer, {
          params: { project_type: "experiment" },
        }),
      select: (d) => collectorUrlFromSdkCode(d?.data?.result),
      staleTime: 5 * 60 * 1000,
      retry: false,
      meta: { errorHandled: true },
      enabled: Boolean(providedClient),
    },
    client,
  );
  return providedClient ? data ?? "" : "";
}
