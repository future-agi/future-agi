import { useContext } from "react";
import {
  QueryClient,
  QueryClientContext,
  useQuery,
} from "@tanstack/react-query";
import { useFeatureAllowed } from "src/hooks/useCapabilities";
import axios, { endpoints } from "src/utils/axios";
import { LANGFUSE_IMPORT_CAPABILITY } from "./constants";
import { scopedConfig, useIntegrationsWorkspaceId } from "./scope";

const NOOP_QUERY_CLIENT = new QueryClient({
  defaultOptions: { queries: { retry: false } },
});

const UNSUPPORTED_ROUTE_STATUSES = new Set([400, 402, 404, 405, 501]);

export const isUnsupportedLangfuseProbeError = (error) => {
  const status =
    error?.response?.status ?? error?.statusCode ?? error?.status ?? null;
  return UNSUPPORTED_ROUTE_STATUSES.has(status);
};

/**
 * Runtime detection for whether this deployment supports Langfuse trace import.
 *
 * 1. If /api/capabilities/ explicitly answers `features.langfuse_import.allowed`,
 *    use that server decision directly.
 * 2. Otherwise probe the integrations connections endpoint with
 *    `platform=langfuse&page_size=1`. A 2xx response confirms the import route
 *    and platform choice are live; 400/402/404/405/501 confirm the deployment
 *    does not support Langfuse import.
 */
export default function useLangfuseImportCapability({ enabled = true } = {}) {
  const queryClient = useContext(QueryClientContext);
  const workspaceId = useIntegrationsWorkspaceId();
  const canQuery = Boolean(enabled && queryClient);

  const feature = useFeatureAllowed(LANGFUSE_IMPORT_CAPABILITY, {
    enabled: canQuery,
  });
  const hasExplicitCapability = feature?.isKnown === true;

  const probeQuery = useQuery(
    {
      queryKey: [
        "integrations",
        "langfuse-import-capability",
        workspaceId || "current",
      ],
      queryFn: async ({ signal }) => {
        try {
          await axios.get(endpoints.integrations.connections.list, {
            params: { platform: "langfuse", page_size: 1 },
            upgradeRefusalHandled: true,
            signal,
            ...scopedConfig(workspaceId),
          });
          return true;
        } catch (error) {
          if (isUnsupportedLangfuseProbeError(error)) {
            return false;
          }
          throw error;
        }
      },
      enabled: Boolean(canQuery && !feature?.isLoading && !hasExplicitCapability),
      staleTime: 1000 * 60 * 5,
      retry: false,
      meta: { errorHandled: true },
    },
    queryClient ?? NOOP_QUERY_CLIENT,
  );

  if (!enabled) {
    return { supported: false, isLoading: false, isKnown: false };
  }

  if (hasExplicitCapability) {
    return {
      supported: feature.allowed === true,
      isLoading: false,
      isKnown: true,
    };
  }

  if (typeof probeQuery.data === "boolean") {
    return {
      supported: probeQuery.data,
      isLoading: false,
      isKnown: true,
    };
  }

  if (feature?.isLoading || probeQuery.isLoading || probeQuery.isFetching) {
    return {
      supported: false,
      isLoading: true,
      isKnown: false,
    };
  }

  return {
    supported: false,
    isLoading: false,
    isKnown: false,
  };
}
