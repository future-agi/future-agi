import { useSnackbar } from "notistack";
import { VALIDATION_RESPONSE_STATE } from "src/api/simulate-environments/scenarios";
import type { HarnessScenarioValidateResponseApi } from "src/generated/api-contracts/api.schemas";
import { LIFECYCLE_COPY } from "../scenarios.constants";
import { DRAFTS_COPY } from "../../workspace.constants";
import type { AmendResponse } from "./scenariosStep.types";

export default function useScenarioToasts() {
  const { enqueueSnackbar } = useSnackbar();

  // Surface an amend's receipts: a refusal (a field that is proved, not
  // described) wins the message with its `why`; otherwise the success label.
  const surfaceReceipts = (
    data: AmendResponse | undefined,
    successLabel: string,
  ) => {
    const refused = (data?.receipts || []).filter(
      (r) => r.outcome === "refused",
    );
    if (refused.length) {
      enqueueSnackbar(refused[0].why || `${refused.length} change(s) refused`, {
        variant: "warning",
        autoHideDuration: 8000,
      });
      return;
    }
    // With versioning on the edit waits in the unsaved changes; a null draft
    // means the edit undid them.
    const label = data?.draft ? DRAFTS_COPY.addedToDraft : successLabel;
    enqueueSnackbar(label, { variant: "success", autoHideDuration: 4000 });
  };

  const surfaceValidationOutcome = (
    response: HarnessScenarioValidateResponseApi | undefined,
    count: number,
  ) => {
    if (response?.state === VALIDATION_RESPONSE_STATE.READY) {
      enqueueSnackbar(LIFECYCLE_COPY.validate.nothing, { variant: "info" });
      return;
    }
    if (response?.state === VALIDATION_RESPONSE_STATE.UNAVAILABLE) {
      enqueueSnackbar(LIFECYCLE_COPY.validate.unavailable, {
        variant: "warning",
      });
      return;
    }
    enqueueSnackbar(LIFECYCLE_COPY.validate.progress(count), {
      variant: "success",
    });
  };

  return { surfaceReceipts, surfaceValidationOutcome };
}
