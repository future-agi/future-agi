import { useQuery } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath, isContractedApiPath } from "src/api/contracts/api-surface";
import { useOrganization } from "src/contexts/OrganizationContext";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { variablesOf } from "src/sections/common/EvalTypes/dagModel";
import { dagRefusalOf } from "../types/dagEditorModel";

/** Child eval inputs are resolved by the scoped backend, including in drafts. */
export default function useDagInputs(dag) {
  const { currentOrganizationId } = useOrganization();
  const { currentWorkspaceId } = useWorkspace();
  const evals = (dag?.nodes ?? []).filter((node) => node.kind === "eval");
  const hasEval = evals.length > 0;
  // A new eval node names no eval yet, so there is nothing to ask.
  const unpicked = evals.some((node) => !node.template_id);
  const query = useQuery({
    queryKey: [
      "evals",
      "dag-inputs",
      currentOrganizationId,
      currentWorkspaceId,
      dag,
    ],
    queryFn: async () => {
      const dagInputsTemplate = "/model-hub/eval-templates/dag/inputs/";
      if (!isContractedApiPath(dagInputsTemplate)) {
        throw new Error("DAG input inspection is not available on this server version.");
      }
      const { data } = await axios.post(
        apiPath("/model-hub/eval-templates/dag/inputs/"),
        { dag },
      );
      return data.result.required_keys;
    },
    enabled: hasEval && !unpicked,
    retry: false,
  });
  let reasons = [];
  if (unpicked) reasons = ["Pick an eval for each Eval node"];
  else if (hasEval && query.isError)
    reasons = [dagRefusalOf(query.error, "Could not resolve eval inputs")];
  else if (hasEval && (query.isFetching || !query.data))
    reasons = ["Loading eval inputs"];
  const vars = [
    ...new Set(hasEval ? query.data ?? [] : variablesOf(dag)),
  ].filter((v) => v !== "output");
  return { vars, reasons };
}
