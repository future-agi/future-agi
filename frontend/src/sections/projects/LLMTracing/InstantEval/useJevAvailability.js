import { useApiKeysStatus } from "src/api/model/api-keys";
import useDecisionModels from "src/api/evaluations/decision-models";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";
import {
  CREDENTIAL_MODE,
  PAYER,
  getModelEligibility,
} from "src/sections/develop-detail/Common/modelAccess";
import { isNativeJevModel } from "src/sections/evals/utils/decisionModels";
import { INSTANT_EVAL_MODEL } from "./instantEvalPayloads";
import { AI_PROVIDERS_SETTINGS_PATH, JEV_KEY_NEEDED } from "./useInstantEval";

export const JEV_PROVIDER = "typesafe";

function findNativeJevConnection(groups) {
  const connections = (Array.isArray(groups) ? groups : []).flatMap(
    (group) => group?.connections || [],
  );
  const native = connections.filter((connection) =>
    isNativeJevModel(connection?.model_name),
  );
  if (!native.length) return null;
  return (
    native.find((connection) => connection.model_name === INSTANT_EVAL_MODEL) ||
    native.find(
      (connection) =>
        getModelEligibility(connection, connection.is_available).selectable,
    ) ||
    native[0]
  );
}

// Jev runs BYOK-first when the organization has saved a TypeSafe key under
// Settings -> AI Providers, and on Cloud falls back to managed gateway
// routing (Future AGI credits) when the decision-models catalog reports a
// managed-eligible native Jev connection. Jev is in every self-hosted edition
// (Community included), where only the organization's own key applies and the
// plan message never shows. Saving or deleting a key invalidates both the
// key-status and decision-models queries so the gate updates without a reload.
export function useJevAvailability() {
  const deployment = useDeploymentMode();
  const capability = useFeatureAllowed(CAPABILITY.JEV_MODELS);
  const selfHosted = deployment.isSuccess && !deployment.isCloud;
  const allowed = selfHosted || capability.allowed;
  const keys = useApiKeysStatus({ enabled: allowed });
  // A key status that couldn't be read (no earlier read either) is not a
  // missing key: the server checks availability at the start and refuses with
  // JEV_KEY_MISSING (or a credit error), which the page links appropriately.
  const keysUnknown = keys.isError && keys.data == null;
  const hasKey = Boolean(
    (keys.data || []).find((provider) => provider.provider === JEV_PROVIDER)
      ?.hasKey,
  );
  // BYOK wins immediately when a key is saved; on Cloud with no saved key,
  // consult decision-model eligibility for managed Future AGI credits access.
  const checkManaged = Boolean(
    allowed &&
      deployment.isCloud &&
      !deployment.isLoading &&
      !keys.isLoading &&
      !hasKey &&
      !keysUnknown,
  );
  const decisionCatalog = useDecisionModels(checkManaged, {
    retry: false,
    meta: { errorHandled: true },
  });
  const nativeJev = checkManaged
    ? findNativeJevConnection(decisionCatalog.data)
    : null;
  const managedEligibility = nativeJev
    ? getModelEligibility(nativeJev, false)
    : null;
  const managedAvailable = Boolean(
    managedEligibility?.mode === CREDENTIAL_MODE.MANAGED &&
      managedEligibility.selectable,
  );
  const gatewayByokAvailable = Boolean(
    nativeJev &&
      managedEligibility?.mode === CREDENTIAL_MODE.BYOK &&
      nativeJev.is_available === true,
  );
  const isLoading =
    deployment.isLoading ||
    (!selfHosted && capability.isLoading) ||
    (allowed && keys.isLoading) ||
    (checkManaged && decisionCatalog.isLoading);

  if (!allowed)
    return {
      available: false,
      mode: CREDENTIAL_MODE.UNAVAILABLE,
      payer: null,
      isLoading,
      reason:
        "Ask AI isn't available in this workspace yet. Ask your Future AGI admin to set it up.",
    };
  if (hasKey || gatewayByokAvailable)
    return {
      available: true,
      mode: CREDENTIAL_MODE.BYOK,
      payer: PAYER.OWN_PROVIDER_KEY,
      isLoading,
      reason: null,
    };
  if (keysUnknown)
    return {
      available: true,
      mode: null,
      payer: null,
      isLoading,
      reason: null,
    };
  if (managedAvailable)
    return {
      available: true,
      mode: CREDENTIAL_MODE.MANAGED,
      payer: PAYER.FUTURE_AGI_CREDITS,
      isLoading,
      reason: null,
      settingsPath: AI_PROVIDERS_SETTINGS_PATH,
    };
  return {
    available: false,
    mode: CREDENTIAL_MODE.UNAVAILABLE,
    payer: null,
    isLoading,
    reason: JEV_KEY_NEEDED,
    settingsPath: AI_PROVIDERS_SETTINGS_PATH,
  };
}
