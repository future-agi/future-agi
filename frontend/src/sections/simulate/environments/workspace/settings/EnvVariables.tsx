import { Box, Stack, Typography } from "@mui/material";

import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import CopyButton from "src/sections/common/ux/CopyButton";
import type { envVarGroups } from "./envVarGroups";
import { MONO } from "./settings.styles";

type EnvVarGroups = ReturnType<typeof envVarGroups>;

const MASK = "••••••••••••";

function RowDivider() {
  return <Box sx={{ borderBottom: "1px solid", borderColor: "divider" }} />;
}

// A neutral tag: 11/500 secondary text on action.selected, radius 4.
function KindTag({ label }: { label: string }) {
  return (
    <Box
      component="span"
      sx={{
        px: 0.75,
        height: 18,
        display: "inline-flex",
        alignItems: "center",
        borderRadius: "4px",
        typography: "s3",
        fontWeight: 500,
        color: "text.secondary",
        bgcolor: "action.selected",
      }}
    >
      {label}
    </Box>
  );
}

// A code agent's config holds its declared tools: list them by name, and show any other
// structured value as JSON rather than "[object Object]".
function configText(value: unknown) {
  if (Array.isArray(value) && value.every((item) => item?.name)) {
    return value.map((item) => item.name).join(", ");
  }
  if (value !== null && typeof value === "object") return JSON.stringify(value);
  return String(value);
}

/**
 * Flatten the two variable groups into the single key · value · kind list Vel's
 * design uses. Secrets have no value returned (encrypted, addressed by name), so
 * they render masked; config carries real values. Credential files are NOT env
 * variables — they are mounted files, so they get their own section, not a row
 * here. `kind` fills the chip slot the design has (its mock `usedBy` field is not
 * in the §6 payload, so the honest signal is which group the variable came from).
 */
function envVarRows(groups: EnvVarGroups) {
  return [
    ...groups.secrets.map((name: string) => ({
      key: name,
      kind: "Secret",
      value: null,
    })),
    ...Object.entries(groups.config).map(([key, value]) => ({
      key,
      kind: "Config",
      value: configText(value),
    })),
  ];
}

/**
 * The §11 environment-variables view (Secrets + Config only). Matches the
 * design's flat list (key · value · kind chip) but read-only: no add row, no
 * delete, and no eye — a secret's value is never returned, so there is nothing
 * a reveal could show.
 */
export function EnvVarsBody({
  loading,
  groups,
}: {
  loading: boolean;
  groups: EnvVarGroups;
}) {
  const rows = envVarRows(groups);
  if (loading || !rows.length) {
    return (
      <Box sx={{ p: 1.5 }}>
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          {loading
            ? "Loading…"
            : "No variables were recorded for this environment."}
        </Typography>
      </Box>
    );
  }
  return (
    <Stack divider={<RowDivider />}>
      {rows.map((v) => (
        <Stack
          key={`${v.kind}:${v.key}`}
          direction="row"
          alignItems="center"
          spacing={1.5}
          sx={{ px: 1.5, minHeight: 36 }}
        >
          <Typography
            sx={{
              typography: "s1",
              fontWeight: 500,
              fontFamily: MONO,
              width: 220,
              flexShrink: 0,
              pr: 1,
              // A long unbroken identifier (GOOGLE_APPLICATION_CREDENTIALS_JSON)
              // has no space to wrap on, so let it break within the column
              // instead of overflowing into the value.
              overflowWrap: "anywhere",
            }}
          >
            {v.key}
          </Typography>
          {v.value === null ? (
            <Typography
              noWrap
              sx={{
                flex: 1,
                minWidth: 0,
                typography: "s1",
                fontFamily: MONO,
                color: "text.subtitle",
              }}
            >
              {MASK}
            </Typography>
          ) : (
            <OverflowTooltip title={v.value}>
              <Typography
                noWrap
                sx={{
                  flex: 1,
                  minWidth: 0,
                  typography: "s1",
                  fontFamily: MONO,
                  color: "text.subtitle",
                }}
              >
                {v.value}
              </Typography>
            </OverflowTooltip>
          )}
          {/* Same slot on every row so the kind tags line up; secrets have nothing to copy. */}
          <Box sx={{ width: 28, flexShrink: 0, display: "flex" }}>
            {v.value !== null && (
              <CopyButton
                value={v.value}
                tooltip={`Copy ${v.key}`}
                iconSize={14}
              />
            )}
          </Box>
          <KindTag label={v.kind} />
        </Stack>
      ))}
    </Stack>
  );
}

export function CredentialFilesBody({
  files,
}: {
  files: { environment_name: string }[];
}) {
  return (
    <Stack divider={<RowDivider />}>
      {files.map((f) => (
        <Stack
          key={f.environment_name}
          direction="row"
          alignItems="center"
          spacing={1.5}
          sx={{ px: 1.5, minHeight: 36 }}
        >
          <Typography
            sx={{
              flex: 1,
              minWidth: 0,
              typography: "s1",
              fontWeight: 500,
              fontFamily: MONO,
              overflowWrap: "anywhere",
            }}
          >
            {f.environment_name}
          </Typography>
          <KindTag label="File" />
        </Stack>
      ))}
    </Stack>
  );
}
