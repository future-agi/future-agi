import {
  Alert,
  Box,
  Button,
  MenuItem,
  Stack,
  TextField,
  type TextFieldProps,
} from "@mui/material";
import {
  Controller,
  type UseFormReturn,
  useController,
  useWatch,
} from "react-hook-form";
import type { HeldOutFormValues } from "./heldOutFormSchema";

type HeldOutForm = UseFormReturn<HeldOutFormValues>;

function HeldOutTextField({
  form,
  name,
  ...props
}: TextFieldProps & {
  form: HeldOutForm;
  name: "checkpoint" | "baseUrl" | "model" | "apiKey";
}) {
  const {
    field: { ref, ...field },
    fieldState: { error },
  } = useController({ control: form.control, name });
  return (
    <TextField
      size="small"
      fullWidth
      {...props}
      {...field}
      inputRef={ref}
      error={Boolean(error)}
      helperText={error?.message}
    />
  );
}

interface StartHeldOutFormProps {
  form: HeldOutForm;
  isStarting: boolean;
  startError: string | null;
  onSubmit: () => void;
  onClose: () => void;
}

export default function StartHeldOutForm({
  form,
  isStarting,
  startError,
  onSubmit,
  onClose,
}: StartHeldOutFormProps) {
  const { control } = form;
  const trains = useWatch({ control, name: "trains" });

  return (
    <Box
      component="form"
      noValidate
      onSubmit={onSubmit}
      data-testid="start-blind-eval-form"
      sx={{
        mb: 2,
        p: 1.5,
        borderRadius: 1,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.default",
      }}
    >
      <Stack spacing={1.5}>
        <Stack direction={{ xs: "column", sm: "row" }} spacing={1.5}>
          <HeldOutTextField
            form={form}
            name="checkpoint"
            label="Checkpoint ID"
            required
          />
          <Controller
            control={control}
            name="trains"
            render={({ field: { ref, ...field } }) => (
              <TextField
                {...field}
                inputRef={ref}
                size="small"
                select
                label="Mode"
                sx={{ minWidth: 160 }}
              >
                <MenuItem value="model">Policy only (model)</MenuItem>
                <MenuItem value="agent">Hosted agent</MenuItem>
              </TextField>
            )}
          />
          <Controller
            control={control}
            name="trials"
            render={({
              field: { ref, onChange, ...field },
              fieldState: { error },
            }) => (
              <TextField
                {...field}
                inputRef={ref}
                size="small"
                type="number"
                label="Trials"
                inputProps={{ min: 1, max: 3 }}
                onChange={(e) =>
                  onChange(
                    Math.max(1, Math.min(3, Number(e.target.value) || 1)),
                  )
                }
                error={Boolean(error)}
                helperText={error?.message}
                sx={{ width: 100 }}
              />
            )}
          />
        </Stack>
        <Stack direction={{ xs: "column", sm: "row" }} spacing={1.5}>
          <HeldOutTextField
            form={form}
            name="baseUrl"
            label="Policy endpoint base URL"
            placeholder="https://policy.example.com/v1"
            required
          />
          <HeldOutTextField
            form={form}
            name="model"
            label="Model name"
            required={trains === "model"}
          />
          <HeldOutTextField
            form={form}
            name="apiKey"
            type="password"
            label="Policy API key"
            required
          />
        </Stack>
        {startError && <Alert severity="error">{startError}</Alert>}
        <Stack direction="row" justifyContent="flex-end" spacing={1}>
          <Button size="small" variant="outlined" onClick={onClose}>
            Close
          </Button>
          <Button
            size="small"
            type="submit"
            variant="contained"
            disabled={isStarting}
          >
            {isStarting ? "Starting…" : "Run blind evaluation"}
          </Button>
        </Stack>
      </Stack>
    </Box>
  );
}
