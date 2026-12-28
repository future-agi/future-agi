import { zodResolver } from "@hookform/resolvers/zod";
import { Box, Button, Stack, TextField, Typography } from "@mui/material";
import { useController, useForm } from "react-hook-form";

import { useUpdateEnvironmentEgressDomains } from "src/api/simulate-environments/environments";
import { getApiErrorText } from "src/utils/apiError";
import ViewerLock from "../../components/ViewerLock";
import { WORKSPACE_COPY } from "../workspace.constants";
import { MONO } from "./settings.styles";
import {
  SAVED_BY_BUTTON,
  egressDomainsSchema,
  type EgressDomainsInput,
  type EgressDomainsValues,
} from "./settingsFormSchemas";

export default function EgressDomainsField({
  envId,
  currentDomains,
  canChange,
  canEdit,
  benchmarkLocked,
}: {
  envId: string;
  currentDomains: string[];
  canChange: boolean;
  canEdit: boolean;
  benchmarkLocked: boolean;
}) {
  const update = useUpdateEnvironmentEgressDomains();
  const currentText = currentDomains.join(", ");
  const { control, handleSubmit, reset, setError, clearErrors } = useForm<
    EgressDomainsInput,
    unknown,
    EgressDomainsValues
  >({
    ...SAVED_BY_BUTTON,
    resolver: zodResolver(egressDomainsSchema),
    defaultValues: { domains: null },
  });
  const {
    field: { value, onChange, onBlur, ref },
    fieldState: { error },
  } = useController({ control, name: "domains" });
  const text = value ?? currentText;

  const save = handleSubmit(({ domains }) =>
    update.mutate(
      { id: envId, allowedEgressDomains: domains },
      {
        onSuccess: () => reset(),
        onError: (failure) =>
          setError("domains", {
            message:
              getApiErrorText(failure) || "Couldn't update egress domains.",
          }),
      },
    ),
  );

  return (
    <Stack spacing={1} sx={{ p: 1.5 }}>
      {canChange ? (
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
              clearErrors("domains");
            }}
            placeholder="api.example.com, turn.example.com"
            error={Boolean(error)}
            helperText={
              error?.message ||
              "Comma-separated public hostnames (no scheme or path). Applies to future runs."
            }
            inputProps={{
              "aria-label": "Additional egress domains",
              readOnly: !canEdit,
              style: { fontFamily: MONO },
            }}
            sx={{ flex: 1, maxWidth: 460 }}
          />
          <Box sx={{ mt: { sm: 0.25 } }}>
            <ViewerLock locked={!canEdit} title={WORKSPACE_COPY.viewer.rename}>
              <Button
                variant="outlined"
                size="small"
                onClick={save}
                disabled={
                  !canEdit ||
                  text.trim() === currentText.trim() ||
                  update.isPending
                }
                color="inherit"
              >
                {update.isPending ? "Saving…" : "Save domains"}
              </Button>
            </ViewerLock>
          </Box>
        </Stack>
      ) : (
        <>
          <Typography
            sx={{
              typography: "s1",
              fontFamily: currentText ? MONO : undefined,
              color: currentText ? "text.primary" : "text.secondary",
            }}
          >
            {currentText || "None"}
          </Typography>
          {benchmarkLocked && (
            <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
              Locked public benchmark releases cannot change egress domains.
            </Typography>
          )}
        </>
      )}
    </Stack>
  );
}
