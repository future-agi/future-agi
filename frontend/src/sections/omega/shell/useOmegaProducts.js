import { useCallback, useMemo, useSyncExternalStore } from "react";
import { useQueryClient } from "@tanstack/react-query";

import { useCapabilities } from "src/hooks/useCapabilities";

import { isDeploymentsOff } from "../deployments/lib/engineHint";
import {
  SANDBOXES_UNAVAILABLE,
  isSandboxesOff,
} from "../sandboxes/lib/offerCopy";
import { isRouteRefusedByGateway } from "../sandboxes/lib/routeCapabilities";
import { isOmegaConsoleEnabled } from "./flags";

import {
  OMEGA_PRODUCT,
  OMEGA_PRODUCTS,
  ROLLOUT_STALE_MS,
  capabilityIdFor,
  isListed,
  partCapabilityId,
  productStatus,
} from "./rollout";

const HOSTED_PART = {
  [OMEGA_PRODUCT.SANDBOXES]: partCapabilityId("hosted_sandboxes"),
  [OMEGA_PRODUCT.DEPLOYMENTS]: partCapabilityId("hosted_deployments"),
};
const SELF_HOSTED_MODES = new Set(["oss", "oss_locked", "enterprise"]);
const isNotAdmitted = (feature) =>
  feature?.allowed === false && feature.reason_code === "PRODUCT_NOT_ADMITTED";

function hasDeploymentsEngineMissing(queryClient, workspaceId) {
  if (workspaceId === null || workspaceId === undefined || workspaceId === "") {
    return false;
  }
  const listQuery = queryClient.getQueryCache().find({
    queryKey: ["omega-deployments", workspaceId, "list"],
    exact: true,
  });
  if (!listQuery || listQuery.state.status === "success") {
    return false;
  }
  return (
    listQuery.state.status === "error" &&
    isDeploymentsOff(listQuery.state.error)
  );
}

function isSandboxesDeploymentOffData(data) {
  if (!data || typeof data !== "object") {
    return false;
  }
  if (data.facts?.marker === "deployment-off") {
    return true;
  }
  const refusal = data.caps?.createRefusal;
  return (
    refusal?.code === SANDBOXES_UNAVAILABLE &&
    (!refusal.field || refusal.field === "deployment")
  );
}

function sandboxesQueryNeedsSetup(query) {
  if (!query) {
    return null;
  }
  const { status, error, data } = query.state;
  if (status === "error") {
    if (isSandboxesOff(error) || isRouteRefusedByGateway(error)) {
      return true;
    }
    return isSandboxesDeploymentOffData(data);
  }
  if (status === "success") {
    return isSandboxesDeploymentOffData(data);
  }
  return null;
}

function hasSandboxesSetupMissing(queryClient, workspaceId) {
  if (workspaceId === null || workspaceId === undefined || workspaceId === "") {
    return false;
  }
  const cache = queryClient.getQueryCache();
  const listResult = sandboxesQueryNeedsSetup(
    cache.find({
      queryKey: ["omega-sandboxes", workspaceId, "list"],
      exact: true,
    }),
  );
  if (listResult !== null) {
    return listResult;
  }
  return (
    sandboxesQueryNeedsSetup(
      cache.find({
        queryKey: ["omega-sandboxes", workspaceId, "settings"],
        exact: true,
      }),
    ) === true
  );
}

/**
 * Product admission and hosted-withheld sidebar information share one cached
 * /api/capabilities/ observation. The informational rows never change
 * statusOf/listed, which still decide route access and working navigation.
 */
export function useOmegaProducts({ workspaceId = null } = {}) {
  // Plain Future AGI builds (flag off) keep the capabilities query's default.
  const { data, isLoading, isError } = useCapabilities({
    staleTime: isOmegaConsoleEnabled() ? ROLLOUT_STALE_MS : Infinity,
  });
  const queryClient = useQueryClient();
  const subscribeQueryCache = useCallback(
    (onStoreChange) => queryClient.getQueryCache().subscribe(onStoreChange),
    [queryClient],
  );
  const getDeploymentsMissing = useCallback(
    () => hasDeploymentsEngineMissing(queryClient, workspaceId),
    [queryClient, workspaceId],
  );
  const deploymentsEngineMissing = useSyncExternalStore(
    subscribeQueryCache,
    getDeploymentsMissing,
    () => false,
  );
  const getSandboxesMissing = useCallback(
    () => hasSandboxesSetupMissing(queryClient, workspaceId),
    [queryClient, workspaceId],
  );
  const sandboxesSetupMissing = useSyncExternalStore(
    subscribeQueryCache,
    getSandboxesMissing,
    () => false,
  );
  return useMemo(() => {
    const statuses = Object.fromEntries(
      OMEGA_PRODUCTS.map((product) => [
        product,
        productStatus(data, product, { isLoading, isError }),
      ]),
    );
    // Cloud and EU share display_mode=cloud. No hostname inference, extra
    // mode query, or cached-data fallback while this observation is unreadable.
    const isHosted = !isLoading && !isError && data?.display_mode === "cloud";
    const isSelfHosted =
      !isLoading && !isError && SELF_HOSTED_MODES.has(data?.display_mode);
    const explicitlyDenied = (product) => {
      if (isLoading || isError) return false;
      const feature = data?.features?.[capabilityIdFor(product)];
      if (!feature) return false;
      return (
        feature.allowed === false &&
        feature.reason_code !== "PRODUCT_PAUSED" &&
        feature.reason_code !== "RESOLVER_UNAVAILABLE"
      );
    };
    return {
      isLoading,
      isHosted,
      isSelfHosted,
      statusOf: (product) => statuses[product],
      listed: (product) => isListed(statuses[product]),
      explicitlyDenied,
      hostedWithheld: (product) =>
        isHosted &&
        Boolean(HOSTED_PART[product]) &&
        isNotAdmitted(data?.features?.[HOSTED_PART[product]]) &&
        isNotAdmitted(data?.features?.[capabilityIdFor(product)]),
      needsSetup: (product) =>
        isSelfHosted &&
        ((product === OMEGA_PRODUCT.DEPLOYMENTS && deploymentsEngineMissing) ||
          (product === OMEGA_PRODUCT.SANDBOXES && sandboxesSetupMissing)),
    };
  }, [
    data,
    isLoading,
    isError,
    deploymentsEngineMissing,
    sandboxesSetupMissing,
  ]);
}

export function useOmegaProductStatus(product) {
  return useOmegaProducts().statusOf(product);
}
