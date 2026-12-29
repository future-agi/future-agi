import { LoadingButton } from "@mui/lab";
import { Box, Button } from "@mui/material";
import { useFormState, type Control } from "react-hook-form";

import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import type {
  AgentFormOutput,
  AgentFormValues,
} from "../agentDefinitionSchema";

interface AgentFormActionsProps {
  control: Control<AgentFormValues, unknown, AgentFormOutput>;
  onCancel: () => void;
  onSave: () => void;
}

/** Cancel and Save, shown once the form has edits. Reads the form's state here
 * so the first edit renders these buttons and not the whole form. */
export default function AgentFormActions({
  control,
  onCancel,
  onSave,
}: AgentFormActionsProps) {
  const { isDirty, isSubmitting } = useFormState({ control });
  const { canEdit } = useSimulationAccess();
  if (!isDirty) return null;

  return (
    <Box display="flex" gap={1}>
      <Button
        variant="outlined"
        size="small"
        disabled={isSubmitting}
        onClick={onCancel}
      >
        Cancel
      </Button>
      <LoadingButton
        variant="contained"
        size="small"
        color="primary"
        onClick={onSave}
        loading={isSubmitting}
        disabled={!canEdit}
      >
        Save
      </LoadingButton>
    </Box>
  );
}
