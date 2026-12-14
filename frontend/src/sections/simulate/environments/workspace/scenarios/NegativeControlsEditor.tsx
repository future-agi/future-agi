import {
  Box,
  Button,
  Chip,
  IconButton,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import {
  CONTROL_SLUG_PATTERN,
  type EditableNegativeControl,
} from "./negativeControlsUtils";

export interface NegativeControlsEditorProps {
  controls: EditableNegativeControl[];
  subGoals: string[];
  disabled?: boolean;
  hideHeader?: boolean;
  onChange: (next: EditableNegativeControl[]) => void;
}

export default function NegativeControlsEditor({
  controls,
  subGoals,
  disabled = false,
  hideHeader = false,
  onChange,
}: NegativeControlsEditorProps) {
  const updateControl = (
    index: number,
    patch: Partial<EditableNegativeControl>,
  ) => {
    const next = controls.map((control, currentIndex) =>
      currentIndex === index ? { ...control, ...patch } : control,
    );
    onChange(next);
  };

  const updateFirstTool = (index: number, toolName: string) => {
    const target = controls[index];
    const hasExistingArgs =
      Object.keys(target.steps[0]?.arguments ?? {}).length > 0;
    if (
      toolName.trim().length === 0 &&
      target.steps.length <= 1 &&
      !hasExistingArgs
    ) {
      updateControl(index, { steps: [] });
      return;
    }
    const currentSteps = target.steps.length
      ? target.steps
      : [{ tool: "", arguments: {} }];
    const nextSteps = currentSteps.map((step, stepIndex) =>
      stepIndex === 0 ? { ...step, tool: toolName } : step,
    );
    updateControl(index, { steps: nextSteps });
  };

  const toggleSubGoal = (index: number, goalName: string) => {
    const target = controls[index];
    const exists = target.must_fail.includes(goalName);
    const nextMustFail = exists
      ? target.must_fail.filter((item) => item !== goalName)
      : [...target.must_fail, goalName];
    updateControl(index, { must_fail: nextMustFail });
  };

  const addControl = () => {
    onChange([
      ...controls,
      {
        name: "",
        why: "",
        steps: [{ tool: "", arguments: {} }],
        must_fail: [],
      },
    ]);
  };

  const removeControl = (index: number) => {
    onChange(controls.filter((_, currentIndex) => currentIndex !== index));
  };

  return (
    <Stack spacing={1.25} data-testid="negative-controls-editor">
      {!hideHeader && (
        <Box>
          <Typography
            sx={{
              typography: "s1",
              fontWeight: "fontWeightMedium",
              color: "text.primary",
            }}
          >
            Must not do
          </Typography>
          <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.25 }}>
            Wrong tool behaviours this scenario&apos;s checks must catch. Editing
            these re-proves the scenario.
          </Typography>
        </Box>
      )}

      {controls.map((control, index) => {
        const trimmedName = control.name.trim();
        const slugMissing = trimmedName.length === 0;
        const slugMalformed =
          !slugMissing && !CONTROL_SLUG_PATTERN.test(trimmedName);
        const slugInvalid = slugMissing || slugMalformed;
        const primaryTool = control.steps[0]?.tool ?? "";
        const toolMissing =
          control.steps.length > 0 && primaryTool.trim().length === 0;

        return (
          <Stack
            key={index}
            spacing={1.25}
            sx={{
              p: 1.5,
              borderRadius: "8px",
              border: "1px solid",
              borderColor: "divider",
            }}
          >
            <Stack
              direction="row"
              alignItems="center"
              justifyContent="space-between"
            >
              <Typography
                sx={{
                  typography: "s3",
                  fontWeight: "fontWeightMedium",
                  color: "text.subtitle",
                }}
              >
                {`Example ${index + 1}`}
              </Typography>
              {!disabled && (
                <Tooltip arrow title="Remove wrong-way example">
                  <IconButton
                    size="small"
                    aria-label="Remove wrong-way example"
                    onClick={() => removeControl(index)}
                    sx={{ color: "text.subtitle" }}
                  >
                    <Iconify icon="solar:trash-bin-trash-linear" width={16} />
                  </IconButton>
                </Tooltip>
              )}
            </Stack>

            <TextField
              size="small"
              fullWidth
              label="Control slug"
              placeholder="skip_verify"
              value={control.name}
              disabled={disabled}
              error={slugInvalid}
              InputLabelProps={{ shrink: true }}
              helperText={
                slugMissing
                  ? "Required. Use lowercase letters, digits, hyphens, or underscores."
                  : slugMalformed
                    ? "Use lowercase letters, digits, hyphens, or underscores."
                    : undefined
              }
              onChange={(event) =>
                updateControl(index, { name: event.target.value })
              }
            />

            <TextField
              size="small"
              fullWidth
              label="Wrong behaviour"
              placeholder="Issues a refund without verifying identity"
              value={control.why}
              disabled={disabled}
              InputLabelProps={{ shrink: true }}
              onChange={(event) =>
                updateControl(index, { why: event.target.value })
              }
            />

            <TextField
              size="small"
              fullWidth
              label="Tool name"
              placeholder="issue_refund"
              value={primaryTool}
              disabled={disabled}
              error={toolMissing}
              InputLabelProps={{ shrink: true }}
              helperText={
                toolMissing
                  ? "Enter the tool name for this wrong-way step."
                  : undefined
              }
              onChange={(event) => updateFirstTool(index, event.target.value)}
            />

            {subGoals.length > 0 && (
              <Stack spacing={0.5}>
                <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
                  Sub-goals that must fail
                </Typography>
                <Stack direction="row" flexWrap="wrap" gap={0.75}>
                  {subGoals.map((goalName) => {
                    const selected = control.must_fail.includes(goalName);
                    return (
                      <Chip
                        key={goalName}
                        size="small"
                        label={goalName}
                        variant={selected ? "filled" : "outlined"}
                        color={selected ? "primary" : "default"}
                        disabled={disabled}
                        onClick={() => toggleSubGoal(index, goalName)}
                      />
                    );
                  })}
                </Stack>
              </Stack>
            )}
          </Stack>
        );
      })}

      {!disabled && (
        <Box>
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            startIcon={<Iconify icon="solar:add-circle-linear" width={15} />}
            onClick={addControl}
          >
            Add wrong-way example
          </Button>
        </Box>
      )}
    </Stack>
  );
}
