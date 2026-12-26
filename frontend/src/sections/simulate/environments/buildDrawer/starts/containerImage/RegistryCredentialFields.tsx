import { Stack, Typography } from "@mui/material";
import { T12 } from "../../drawerStyles";
import ImageFormField, { type ImageFormControl } from "./ImageFormField";

export default function RegistryCredentialFields({
  control,
  disabled,
}: {
  control: ImageFormControl;
  disabled?: boolean;
}) {
  return (
    <>
      <Stack direction={{ xs: "column", sm: "row" }} spacing={1.25}>
        <ImageFormField
          control={control}
          name="registryUsername"
          label="Registry username"
          disabled={disabled}
          placeholder="ci-readonly"
          sx={{ flex: 1 }}
        />
        <ImageFormField
          control={control}
          name="registryToken"
          label="Read-only token"
          required
          type="password"
          disabled={disabled}
          placeholder="ghp_... or registry token"
          sx={{ flex: 1 }}
        />
      </Stack>
      <Typography sx={{ ...T12, color: "text.secondary" }}>
        Used once to inspect the image; never saved or written to logs.
      </Typography>
    </>
  );
}
