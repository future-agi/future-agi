import PropTypes from "prop-types";
import { Button, DialogActions, DialogContent, Stack } from "@mui/material";
import { zodResolver } from "@hookform/resolvers/zod";
import { useForm } from "react-hook-form";
import { z } from "zod";
import FormTextFieldV2 from "src/components/FormTextField/FormTextFieldV2";
import { validateEnvName, MAX_ENV_NAME } from "./renameEnvironment";

const schema = z.object({
  name: z.string().superRefine((name, ctx) => {
    const check = validateEnvName(name);
    if (!check.ok) ctx.addIssue({ code: "custom", message: check.error });
  }),
});

export default function RenameEnvironmentForm({
  env,
  rename,
  onClose,
  onSave,
}) {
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
              failure?.message || "Couldn't rename the environment. Try again.",
          }),
      },
    );
  });

  return (
    <form onSubmit={submit} noValidate>
      <DialogContent sx={{ pt: 0 }}>
        <Stack sx={{ pt: 1 }}>
          <FormTextFieldV2
            control={control}
            fieldName="name"
            autoFocus
            fullWidth
            label="Environment name"
            helperText={`1–${MAX_ENV_NAME} characters.`}
            inputProps={{ maxLength: MAX_ENV_NAME + 1 }}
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

RenameEnvironmentForm.propTypes = {
  env: PropTypes.shape({ id: PropTypes.string, name: PropTypes.string }),
  rename: PropTypes.shape({
    mutate: PropTypes.func.isRequired,
    isPending: PropTypes.bool,
  }).isRequired,
  onClose: PropTypes.func,
  onSave: PropTypes.func,
};
