import { Button } from "@mui/material";
import {
  useFormState,
  useWatch,
  type Control,
  type FieldValues,
} from "react-hook-form";
import Iconify from "src/components/iconify";
import { AGENT_TYPES, isLiveKitProvider } from "../constants";

function requiredFields(
  step: number,
  { agentType, provider, authenticationMethod }: FieldValues,
): string[] {
  if (step === 0) return ["agentType", "agentName", "languages"];
  if (agentType === AGENT_TYPES.CHAT) return [];
  if (isLiveKitProvider(provider)) {
    return [
      "provider",
      "livekitUrl",
      "livekitApiKey",
      "livekitApiSecret",
      "livekitAgentName",
      "_livekitCredentialsValid",
    ];
  }
  if (provider === "others" && authenticationMethod === "basicAuth") {
    return ["provider", "username", "password"];
  }
  if (provider === "others" && authenticationMethod === "bearerToken") {
    return ["provider", "token"];
  }
  return ["provider"];
}

function isFilled(value: unknown) {
  if (Array.isArray(value)) return value.length > 0;
  if (typeof value === "string") return value.trim() !== "";
  return Boolean(value);
}

interface NextStepButtonProps {
  control: Control<FieldValues>;
  step: number;
  onNext: () => void;
}

export default function NextStepButton({
  control,
  step,
  onNext,
}: NextStepButtonProps) {
  const values = useWatch({ control });
  const { errors } = useFormState({ control });
  const canProceed = requiredFields(step, values).every(
    (field) => isFilled(values[field]) && !errors[field],
  );

  return (
    <Button
      endIcon={
        <Iconify icon="solar:alt-arrow-right-linear" width={14} height={14} />
      }
      onClick={onNext}
      disabled={!canProceed}
      variant="contained"
      color="primary"
    >
      Next
    </Button>
  );
}
