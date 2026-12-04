import PropTypes from "prop-types";
import { Alert, Box, Button, Stack, Typography } from "@mui/material";
import { BANNER_OF, STATUS_OF, clientRowsOf } from "./clientLibraries";

/*
  Client libraries (T39): the clients this workspace calls, their version and
  status, and when each was last seen. Only a retiring client carries a date;
  our own maintained packages say "not affected". The banner sits at the top
  of Developer while the legacy client is still in use.
*/
const cell = {
  typography: "s2",
  py: 0.875,
  px: 1,
  borderBottom: 1,
  borderColor: "divider",
  verticalAlign: "top",
  textAlign: "left",
};

const TONE = {
  success: "status.success.fg",
  warning: "status.warning.fg",
  danger: "status.danger.fg",
  neutral: "text.secondary",
};

export function ClientBanner({ legacy, onOpenGuide, onMigrated }) {
  const b = BANNER_OF(legacy);
  if (!b) return null;
  return (
    <Alert
      severity={b.tone}
      sx={{ mt: 2, typography: "s2", alignItems: "center" }}
      action={
        <Stack direction="row" spacing={1}>
          <Button size="small" variant="outlined" onClick={onOpenGuide}>
            Open migration guide
          </Button>
          <Button size="small" variant="outlined" onClick={onMigrated}>
            Mark as migrated
          </Button>
        </Stack>
      }
    >
      {b.text}
    </Alert>
  );
}

ClientBanner.propTypes = {
  legacy: PropTypes.string.isRequired,
  onOpenGuide: PropTypes.func.isRequired,
  onMigrated: PropTypes.func.isRequired,
};

export function ClientTable({ legacy }) {
  const rows = clientRowsOf(legacy);
  return (
    <Box component="table" sx={{ width: 1, borderCollapse: "collapse" }}>
      <Box component="thead">
        <Box component="tr">
          {["Client", "Version", "Status", "Last seen"].map((h) => (
            <Box
              component="th"
              key={h}
              sx={{
                ...cell,
                typography: "s3",
                color: "text.tertiary",
                fontWeight: 500,
              }}
            >
              {h}
            </Box>
          ))}
        </Box>
      </Box>
      <Box component="tbody">
        {rows.map((r) => {
          const st = STATUS_OF[r.status];
          return (
            <Box component="tr" key={r.id}>
              <Box component="td" sx={cell}>
                <Typography sx={{ typography: "s2" }}>{r.client}</Typography>
                <Typography
                  sx={{
                    typography: "s3",
                    color: "text.tertiary",
                    fontFamily: "ui-monospace, Menlo, monospace",
                  }}
                >
                  {r.pkg}
                </Typography>
              </Box>
              <Box
                component="td"
                sx={{
                  ...cell,
                  fontFamily: "ui-monospace, Menlo, monospace",
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                {r.version}
              </Box>
              <Box component="td" sx={cell}>
                <Typography sx={{ typography: "s2", color: TONE[st.tone] }}>
                  {st.label}
                </Typography>
                {r.note && (
                  <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                    {r.note}
                  </Typography>
                )}
              </Box>
              <Box component="td" sx={{ ...cell, color: "text.secondary" }}>
                {r.seen}
              </Box>
            </Box>
          );
        })}
      </Box>
    </Box>
  );
}

ClientTable.propTypes = { legacy: PropTypes.string.isRequired };
