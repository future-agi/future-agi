import {
  Button,
  DialogActions,
  DialogContent,
  Stack,
  type TextFieldProps,
} from "@mui/material";
import type { ComponentType } from "react";
import { zodResolver } from "@hookform/resolvers/zod";
import { useForm, type Control } from "react-hook-form";
import { z } from "zod";
import type { useRenameEnvironment } from "src/api/simulate-environments/environments";
import FormTextFieldV2 from "src/components/FormTextField/FormTextFieldV2";
import { getApiErrorText } from "src/utils/apiError";
import { validateEnvName, MAX_ENV_NAME } from "./renameEnvironment";

const schema = z.object({
  name: z.string().superRefine((name, ctx) => {
    const check = validateEnvName(name);
    if (check.error) ctx.addIssue({ code: "custom", message: check.error });
  }),
});

// The shared text field, typed for this form: its own props aren't.
const NameField: ComponentType<
  Omit<TextFieldProps, "ref"> & {
    control: Control<z.infer<typeof schema>>;
    fieldName: "name";
  }
> = FormTextFieldV2;

interface RenameEnvironmentFormProps {
  env: { id: string; name?: string };
  rename: Pick<ReturnType<typeof useRenameEnvironment>, "mutate" | "isPending">;
  onClose?: () => void;
  /** Saves a name that isn't on the server yet, instead of renaming. */
  onSave?: (name: string) => void;
}

export default function RenameEnvironmentForm({
  env,
  rename,
  onClose,
  onSave,
}: RenameEnvironmentFormProps) {
  const { control, handleSubmit, setError } = useForm({
    resolver: zodResolver(schema),
    defaultValues: { name: env?.name || "" },
  });

  const submit = handleSubmit(({ name }) => {
    // Enter bypasses the disabled Save button, so guard the in-flight case here
    // too: otherwise a second Enter double-submits the rename.
    if (rename.isPending) return;
    if (onSave) {
      onSave(name.trim());
      onClose?.();
      return;
    }
    rename.mutate(
      { id: env.id, name: name.trim() },
      {
        onSuccess: () => onClose?.(),
        onError: (failure) =>
          setError("name", {
            message:
              getApiErrorText(failure) ||
              "Couldn't rename the environment. Try again.",
          }),
      },
    );
  });

  return (
    <form onSubmit={submit} noValidate>
      <DialogContent sx={{ pt: 0 }}>
        <Stack sx={{ pt: 1 }}>
          <NameField
            control={control}
            fieldName="name"
            autoFocus
            fullWidth
            label="Environment name"
            helperText={`1–${MAX_ENV_NAME} characters.`}
            inputProps={{ maxLength: MAX_ENV_NAME + 1 }}
            InputLabelProps={{ style: { background: "none", paddingRight: 0 } }}
          />
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button color="inherit" onClick={onClose} disabled={rename.isPending}>
          Cancel
        </Button>
        <Button type="submit" variant="contained" disabled={rename.isPending}>
          {rename.isPending ? "Saving…" : "Save"}
        </Button>
      </DialogActions>
    </form>
  );
}
