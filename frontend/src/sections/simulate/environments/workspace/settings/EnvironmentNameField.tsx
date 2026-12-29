import { zodResolver } from "@hookform/resolvers/zod";
import { Box, Button, Stack, TextField, Typography } from "@mui/material";
import { useController, useForm } from "react-hook-form";

import { useRenameEnvironment } from "src/api/simulate-environments/environments";
import { getApiErrorText } from "src/utils/apiError";
import ViewerLock from "../../components/ViewerLock";
import { MAX_ENV_NAME } from "../renameEnvironment";
import { WORKSPACE_COPY } from "../workspace.constants";
import {
  SAVED_BY_BUTTON,
  environmentNameSchema,
  type EnvironmentNameInput,
  type EnvironmentNameValues,
} from "./settingsFormSchemas";

export default function EnvironmentNameField({
  envId,
  currentName,
  canRename,
  canEdit,
  benchmarkLocked,
}: {
  envId: string;
  currentName: string;
  canRename: boolean;
  canEdit: boolean;
  benchmarkLocked: boolean;
}) {
  const rename = useRenameEnvironment();
  const { control, handleSubmit, reset, setError, clearErrors } = useForm<
    EnvironmentNameInput,
    unknown,
    EnvironmentNameValues
  >({
    ...SAVED_BY_BUTTON,
    resolver: zodResolver(environmentNameSchema),
    defaultValues: { name: null },
  });
  const {
    field: { value, onChange, onBlur, ref },
    fieldState: { error },
  } = useController({ control, name: "name" });
  const text = value ?? currentName;

  const save = handleSubmit(({ name }) =>
    rename.mutate(
      { id: envId, name },
      {
        onSuccess: () => reset(),
        onError: (failure) =>
          setError("name", {
            message:
              getApiErrorText(failure) || "Couldn't rename the environment.",
          }),
      },
    ),
  );

  return (
    <Box>
      <Typography sx={{ typography: "s1", fontWeight: 500, mb: 0.625 }}>
        Environment name
      </Typography>
      {canRename ? (
        <>
          <Stack
            direction={{ xs: "column", sm: "row" }}
            spacing={1}
            alignItems={{ sm: "flex-start" }}
          >
            <TextField
              size="small"
              value={text}
              onBlur={onBlur}
              inputRef={ref}
              onChange={(e) => {
                onChange(e);
                clearErrors("name");
              }}
              error={Boolean(error)}
              helperText={error?.message || `1–${MAX_ENV_NAME} characters.`}
              inputProps={{
                "aria-label": "Environment name",
                maxLength: MAX_ENV_NAME + 1,
                readOnly: !canEdit,
              }}
              sx={{ flex: 1, maxWidth: 460 }}
            />
            <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.rename}>
              <Button
                variant="outlined"
                size="small"
                onClick={save}
                disabled={
                  !canEdit || text.trim() === currentName || rename.isPending
                }
                color="inherit"
                sx={{ mt: { sm: 0.25 } }}
              >
                {rename.isPending ? "Renaming…" : "Rename"}
              </Button>
            </ViewerLock>
          </Stack>
          <Typography
            sx={{ typography: "s3", color: "text.subtitle", mt: 0.625 }}
          >
            Renaming changes the identifier used by runs and SDK clients.
          </Typography>
        </>
      ) : (
        <>
          <Typography sx={{ typography: "s1" }}>
            {currentName || "-"}
          </Typography>
          {benchmarkLocked && (
            <Typography
              sx={{ typography: "s3", color: "text.subtitle", mt: 0.625 }}
            >
              Locked public benchmark releases cannot be renamed.
            </Typography>
          )}
        </>
      )}
    </Box>
  );
}
