import { Box, MenuItem, Select, Typography } from "@mui/material";
import { Controller, useWatch } from "react-hook-form";
import { CONTAINER_IMAGE_RUNTIMES } from "src/api/simulate-environments/containerImageWorlds";
import { T12 } from "../../drawerStyles";
import ImageFormField, { type ImageFormControl } from "./ImageFormField";
import { type ImageFormErrors, isTaggedImage } from "./imageWorldFormSchema";

const RUNTIME_LABEL_ID = "container-image-runtime-label";

interface FieldsProps {
  control: ImageFormControl;
  disabled?: boolean;
  errors: ImageFormErrors;
  /** The image or its runtime changed, so an earlier inspection no longer describes it. */
  onEdited: () => void;
}

function ImageField({ control, disabled, errors, onEdited }: FieldsProps) {
  const tagged = isTaggedImage(useWatch({ control, name: "imageRef" }));
  return (
    <ImageFormField
      control={control}
      name="imageRef"
      label="Image"
      required
      mono
      disabled={disabled}
      onEdited={onEdited}
      error={errors.imageRef}
      placeholder="ghcr.io/acme/returns-desk:v1.2 or …@sha256:..."
      helper={
        tagged
          ? "We'll pin this tag to its current digest."
          : "Enter a pinned @sha256:… digest or a :tag (pinned to its current digest during inspection)."
      }
    />
  );
}

function RuntimeField({ control, disabled, onEdited }: FieldsProps) {
  return (
    <Box>
      <Typography
        component="label"
        id={RUNTIME_LABEL_ID}
        sx={{ ...T12, fontWeight: 600, display: "block", mb: 0.5 }}
      >
        Runtime
      </Typography>
      <Controller
        control={control}
        name="runtime"
        render={({ field }) => (
          <Select
            size="small"
            fullWidth
            labelId={RUNTIME_LABEL_ID}
            value={field.value}
            disabled={disabled}
            onChange={(event) => {
              field.onChange(event.target.value);
              onEdited();
            }}
            sx={{
              "& .MuiSelect-select": {
                py: 0.75,
                px: 1,
                minHeight: "unset",
                ...T12,
              },
            }}
          >
            {CONTAINER_IMAGE_RUNTIMES.map((runtime) => (
              <MenuItem key={runtime.id} value={runtime.id} sx={T12}>
                {runtime.label}
              </MenuItem>
            ))}
          </Select>
        )}
      />
    </Box>
  );
}

export default function ImageSourceFields(props: FieldsProps) {
  return (
    <>
      <ImageField {...props} />
      <RuntimeField {...props} />
      <ImageFormField
        control={props.control}
        name="worldName"
        label="World name (optional)"
        disabled={props.disabled}
        placeholder="returns_desk"
        error={props.errors.worldName}
        helper="Defaults to the image repository name if left blank."
      />
    </>
  );
}
