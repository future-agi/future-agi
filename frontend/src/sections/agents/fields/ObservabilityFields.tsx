import { Box, Link, Stack, Typography } from "@mui/material";
import type { ReactNode } from "react";
import type { Control, UseFormTrigger } from "react-hook-form";
import { FormCheckboxField } from "src/components/FormCheckboxField";
import SwitchField from "src/components/Switch/SwitchField";
import CustomTooltip from "src/components/tooltip";
import type { AgentFormValues } from "../agentDefinitionSchema";
import type { Observability } from "./useObservability";

interface ObservabilityFieldProps {
  control: Control<AgentFormValues>;
  trigger: UseFormTrigger<AgentFormValues>;
  observability: Observability;
}

/** The create wizard's switch, in a card that says what observability is for. */
export function ObservabilityCard({
  control,
  trigger,
  observability,
}: ObservabilityFieldProps) {
  const { canImport, canEnable, unavailableReason, unavailableNote } =
    observability;
  return (
    <Box
      display="flex"
      justifyContent="space-between"
      alignItems="flex-start"
      border="1px solid"
      borderColor="divider"
      borderRadius="8px !important"
      zIndex={999}
    >
      <Box display="flex" flexDirection="column" p={1.5}>
        <Typography
          typography="s1"
          fontWeight="fontWeightMedium"
          color="text.primary"
        >
          {unavailableReason
            ? "Enable observability (Unavailable on this deployment)"
            : "Enable observability (Requires API key)"}
        </Typography>
        {unavailableReason ? (
          <Typography
            typography="s2_1"
            fontWeight="fontWeightRegular"
            color="text.secondary"
          >
            {unavailableNote}
          </Typography>
        ) : (
          <Box display="flex" alignItems="center" gap="4px">
            <Typography
              typography="s2_1"
              fontWeight="fontWeightRegular"
              color="text.primary"
            >
              Turn on observability to track calls, monitor logs, and debug
              agent behaviour
            </Typography>
            <Link
              href="https://docs.futureagi.com/docs/observe"
              color="status.info.fg"
              target="_blank"
              rel="noopener noreferrer"
              fontWeight="fontWeightMedium"
              fontSize="11px"
              sx={{ textDecoration: "underline" }}
            >
              Learn more
            </Link>
          </Box>
        )}
      </Box>

      <Box p={0.5}>
        <CustomTooltip
          title={
            unavailableReason ??
            "Add an API key and Assistant ID to enable observability"
          }
          show={!canEnable}
          size="small"
          arrow
          type="black"
        >
          <Box>
            <SwitchField
              control={control}
              fieldName="observabilityEnabled"
              label=""
              labelPlacement="end"
              disabled={!canEnable}
              onChange={() => {
                if (canImport) trigger(["apiKey", "assistantId"]);
              }}
            />
          </Box>
        </CustomTooltip>
      </Box>
    </Box>
  );
}

/** The edit page's checkbox, with the saved connection's health under it. */
export function ObservabilityCheckbox({
  control,
  trigger,
  observability,
  children,
}: ObservabilityFieldProps & { children?: ReactNode }) {
  const { canImport, canEnable, unavailableReason, unavailableNote } =
    observability;
  return (
    <Stack>
      <CustomTooltip
        title={
          unavailableReason ??
          "You need to add api key and assistant id to enable observability"
        }
        show={!canEnable}
        size="small"
        arrow
        type={undefined}
      >
        <span style={{ width: "fit-content" }}>
          <FormCheckboxField
            control={control}
            fieldName="observabilityEnabled"
            label={
              unavailableReason
                ? "Enable Observability (Unavailable on this deployment)"
                : "Enable Observability"
            }
            labelPlacement="end"
            helperText=""
            onChange={() => {
              if (canImport) trigger(["apiKey", "assistantId"]);
            }}
            disabled={!canEnable}
          />
        </span>
      </CustomTooltip>
      <Typography
        typography="s2"
        color="text.secondary"
        sx={{ marginLeft: 1 }}
        fontWeight="500"
      >
        {unavailableReason
          ? unavailableNote
          : "Enable if you want to monitor this agent"}
      </Typography>
      {children}
    </Stack>
  );
}
