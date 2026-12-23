import {
  Box,
  Button,
  CircularProgress,
  Stack,
  Typography,
} from "@mui/material";
import { useEffect } from "react";
import { useWatch, type Control, type UseFormSetValue } from "react-hook-form";
import {
  useLivekitCheck,
  type LivekitCheckStatus,
} from "src/api/agents/livekitCheck";
import SvgColor from "src/components/svg-color";
import type { AgentFormValues } from "../agentDefinitionSchema";
import FormTextInput from "./FormTextInput";

const AUTO_CHECK_DELAY_MS = 1500;

interface AgentNameFieldProps {
  control: Control<AgentFormValues>;
  required: boolean;
}

const AgentNameField = ({ control, required }: AgentNameFieldProps) => (
  <FormTextInput
    control={control}
    fieldName="livekitAgentName"
    label="Agent Name"
    placeholder="e.g. test-agent"
    required={required}
    fullWidth
    size="small"
  />
);

function useFormLivekitCheck(
  control: Control<AgentFormValues>,
  agentDefinitionId?: string,
) {
  const [livekitUrl, livekitApiKey, livekitApiSecret, livekitAgentName] =
    useWatch({
      control,
      name: [
        "livekitUrl",
        "livekitApiKey",
        "livekitApiSecret",
        "livekitAgentName",
      ],
    });
  const check = useLivekitCheck({
    livekitUrl,
    livekitApiKey,
    livekitApiSecret,
    livekitAgentName,
    agentDefinitionId,
  });
  const hasKeys = Boolean(livekitUrl && livekitApiKey && livekitApiSecret);
  return { ...check, hasKeys, hasAgentName: Boolean(livekitAgentName) };
}

const BUTTON_LOOK: Record<
  LivekitCheckStatus,
  { label: string; color: string; borderColor: string }
> = {
  idle: {
    label: "Test Connection",
    color: "text.secondary",
    borderColor: "divider",
  },
  validating: {
    label: "Testing...",
    color: "text.secondary",
    borderColor: "divider",
  },
  valid: {
    label: "Connected",
    color: "status.success.fg",
    borderColor: "status.success.border",
  },
  invalid: {
    label: "Failed",
    color: "status.danger.fg",
    borderColor: "status.danger.border",
  },
};

interface LiveKitManualCheckProps extends AgentNameFieldProps {
  /** The saved agent being edited, whose secret may be shown masked. */
  agentDefinitionId?: string;
}

/** Checks the credentials when asked; the button itself says how it went. */
export function LiveKitManualCheck({
  control,
  required,
  agentDefinitionId,
}: LiveKitManualCheckProps) {
  const { status, error, run, hasKeys, hasAgentName } = useFormLivekitCheck(
    control,
    agentDefinitionId,
  );
  const { label, color, borderColor } = BUTTON_LOOK[status];
  return (
    <>
      <Stack direction="row" spacing={1} alignItems="center">
        <Box sx={{ flex: 1 }}>
          <AgentNameField control={control} required={required} />
        </Box>
        <Button
          variant="outlined"
          size="small"
          onClick={run}
          disabled={status === "validating" || !hasKeys || !hasAgentName}
          sx={{ minWidth: 120, whiteSpace: "nowrap", borderColor, color }}
        >
          {label}
        </Button>
      </Stack>
      {status === "invalid" && error && (
        <Typography typography="s3" color="status.danger.fg" sx={{ mt: -1 }}>
          {error}
        </Typography>
      )}
    </>
  );
}

const RESULT_LOOK = {
  valid: {
    icon: "/assets/icons/ic_success_fill.svg",
    color: "status.success.fg",
  },
  invalid: { icon: "/assets/icons/ic_failed.svg", color: "status.danger.fg" },
};

function CheckResult({
  status,
  error,
}: {
  status: LivekitCheckStatus;
  error: string;
}) {
  if (status === "idle") return null;
  if (status === "validating") {
    return (
      <Box display="flex" alignItems="center" gap={0.75}>
        <CircularProgress size={14} />
        <Typography typography="s2" color="text.secondary">
          Testing connection...
        </Typography>
      </Box>
    );
  }
  const { icon, color } = RESULT_LOOK[status];
  return (
    <Box display="flex" alignItems="center" gap={0.5}>
      <SvgColor src={icon} sx={{ width: 14, height: 14, color }} />
      <Typography typography="s2" fontWeight="fontWeightMedium" color={color}>
        {status === "valid" ? "Connection successful" : error}
      </Typography>
    </Box>
  );
}

interface LiveKitAutoCheckProps {
  control: Control<AgentFormValues>;
  setValue: UseFormSetValue<AgentFormValues>;
}

/** Checks the credentials once they are filled in and typing has paused. */
export function LiveKitAutoCheck({ control, setValue }: LiveKitAutoCheckProps) {
  const { status, error, run, hasKeys, hasAgentName } =
    useFormLivekitCheck(control);
  const isFilled = hasKeys && hasAgentName;

  // `run` changes with the credentials, so each edit restarts the wait.
  useEffect(() => {
    if (!isFilled || status !== "idle") return undefined;
    const timer = setTimeout(run, AUTO_CHECK_DELAY_MS);
    return () => clearTimeout(timer);
  }, [isFilled, status, run]);

  // The wizard's Next button reads this from the form.
  useEffect(() => {
    setValue("_livekitCredentialsValid", status === "valid");
  }, [status, setValue]);

  return (
    <>
      <Stack direction="row" spacing={1.5} alignItems="flex-start">
        <AgentNameField control={control} required />
        <Button
          variant="outlined"
          size="small"
          onClick={run}
          disabled={status === "validating" || !hasKeys}
          sx={{
            borderColor: "action.selected",
            color: "text.primary",
            minWidth: 160,
            mt: 0.25,
            flexShrink: 0,
          }}
        >
          Test Connection
        </Button>
      </Stack>
      <CheckResult status={status} error={error} />
    </>
  );
}
