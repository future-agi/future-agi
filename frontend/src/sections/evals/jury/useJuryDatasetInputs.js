import { useContext, useEffect, useState } from "react";
import {
  QueryClient,
  QueryClientContext,
  useQuery,
} from "@tanstack/react-query";
import axios from "src/utils/axios";
import { isContractedApiPath } from "src/api/contracts/api-surface";
import { isSurfaceShown } from "src/launch/launchSwitch";

export function juryInputKeys(definition) {
  const seats = definition?.seats || [];
  return [
    ...(seats.some((seat) => seat.level === "step") ? ["steps"] : []),
    ...(seats.some((seat) => seat.kind === "check") ? ["checks"] : []),
  ];
}

// A mapping form's variables with the jury's structured inputs added. With
// none to add (the switch OFF, or no step or check seat) the form keeps the
// exact variables array it had without the jury.
export function withJuryInputs(variables, juryInputs) {
  return juryInputs.length
    ? [...new Set([...variables, ...juryInputs])]
    : variables;
}

// The picker that uses this hook also renders with no query provider around
// it. There the jury's query uses an idle client of its own instead of
// failing the whole picker; with a provider it uses the provider's client.
const idleClient = new QueryClient();

export default function useJuryDatasetInputs(
  templateId,
  enabled,
  versionId,
  variables,
  bindingConfig,
  setVersion,
  savedMapping,
) {
  const savedVersionId = bindingConfig?.jury_version_id;
  const bindingKey = JSON.stringify([templateId, savedVersionId]);
  const [hydratedBinding, setHydratedBinding] = useState(null);
  // Resolve the saved pin synchronously, before an old query can prune mappings.
  // After hydration, an explicit user selection (including Default) takes over.
  const hydrating = hydratedBinding !== bindingKey;
  const resolvedVersionId =
    hydrating && savedVersionId ? savedVersionId : versionId;
  useEffect(() => {
    if (!hydrating) return;
    if (savedVersionId) setVersion(savedVersionId);
    setHydratedBinding(bindingKey);
  }, [bindingKey, hydrating, savedVersionId, setVersion]);
  const queryClient = useContext(QueryClientContext) ?? idleClient;
  const definition = useQuery(
    {
      queryKey: ["jury-dataset-inputs", templateId, resolvedVersionId],
      queryFn: async () =>
        (
          await axios.get(
            (() => {
              const tmpl = "/model-hub/eval-templates/{template_id}/composite/jury/config/";
              if (!isContractedApiPath(tmpl)) {
                throw new Error("Jury config is not available on this server version.");
              }
              return tmpl.replace("{template_id}", encodeURIComponent(String(templateId)));
            })(),
            {
              params: resolvedVersionId
                ? { version_id: resolvedVersionId }
                : {},
            },
          )
        ).data.result,
      enabled: Boolean(templateId && enabled && isSurfaceShown("evals.jury")),
      placeholderData: (previous) => previous,
    },
    queryClient,
  );
  // Do not prune a reopened binding while its immutable definition loads.
  const keys =
    definition.data && !definition.isPlaceholderData
      ? juryInputKeys(definition.data)
      : enabled && isSurfaceShown("evals.jury")
        ? Object.keys(savedMapping || {}).filter((key) =>
            ["steps", "checks"].includes(key),
          )
        : [];
  return [...new Set([...variables, ...keys])];
}
