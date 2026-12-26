import type { ChangeEvent } from "react";
import { Box, Button, Stack, Typography } from "@mui/material";
import type { UseFormSetValue } from "react-hook-form";
import { T12 } from "../../drawerStyles";
import ImageFormField, { type ImageFormControl } from "./ImageFormField";
import type { ImageWorldFormValues } from "./imageWorldFormSchema";

const ARTIFACTS = [
  {
    name: "suppliedOpenapi",
    title: "OpenAPI spec (JSON or YAML)",
    accept: ".json,.yaml,.yml",
    uploadLabel: "Upload OpenAPI spec",
    label: "Supplied OpenAPI spec",
    placeholder: "Paste openapi.json / openapi.yaml or upload above",
  },
  {
    name: "suppliedSchemaSql",
    title: "SQL schema dump (DDL only)",
    accept: ".sql",
    uploadLabel: "Upload SQL schema dump",
    label: "Supplied SQL schema",
    placeholder: "Paste pg_dump --schema-only / schema.sql or upload above",
  },
  {
    name: "suppliedMcpTools",
    title: "MCP tools list (JSON)",
    accept: ".json",
    uploadLabel: "Upload MCP tools JSON",
    label: "Supplied MCP tools",
    placeholder: 'Paste MCP tools/list JSON ({"tools": [...]}) or upload above',
  },
] as const;

export default function SuppliedArtifactFields({
  control,
  setValue,
  disabled,
  onEdited,
}: {
  control: ImageFormControl;
  setValue: UseFormSetValue<ImageWorldFormValues>;
  disabled?: boolean;
  onEdited: () => void;
}) {
  const fillFromFile =
    (name: (typeof ARTIFACTS)[number]["name"]) =>
    async ({ target }: ChangeEvent<HTMLInputElement>) => {
      const file = target.files?.[0];
      if (!file) return;
      setValue(name, await file.text());
      onEdited();
      // So the same file can be picked again after an edit.
      target.value = "";
    };

  return (
    <>
      <Typography sx={{ ...T12, color: "text.secondary" }}>
        For apps that generate specs at runtime (e.g. FastAPI, Express, Nest).
        Supplied artifacts are labelled as <strong>Supplied</strong> in review
        and sealed release metadata.
      </Typography>
      {ARTIFACTS.map((artifact) => (
        <Box key={artifact.name}>
          <Stack
            direction="row"
            justifyContent="space-between"
            alignItems="center"
            sx={{ mb: 0.5 }}
          >
            <Typography sx={{ ...T12, fontWeight: 600 }}>
              {artifact.title}
            </Typography>
            <Button
              component="label"
              size="small"
              variant="outlined"
              disabled={disabled}
              sx={{ ...T12, minWidth: 0, py: 0 }}
            >
              Upload file
              <input
                type="file"
                hidden
                accept={artifact.accept}
                aria-label={artifact.uploadLabel}
                onChange={fillFromFile(artifact.name)}
              />
            </Button>
          </Stack>
          <ImageFormField
            control={control}
            name={artifact.name}
            label={artifact.label}
            mono
            multiline
            minRows={2}
            disabled={disabled}
            onEdited={onEdited}
            placeholder={artifact.placeholder}
          />
        </Box>
      ))}
    </>
  );
}
