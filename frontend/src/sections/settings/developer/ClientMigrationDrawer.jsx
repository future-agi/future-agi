import PropTypes from "prop-types";
import { Box, Button, IconButton, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import CodeBlock from "src/components/code-block";
import SideDrawer from "src/sections/simulate-v2/components/SideDrawer";
import {
  CALL_CHANGES,
  CHECK_CMD,
  CHECK_OUTPUT,
  CODEMOD_CMD,
  IMPORT_WARNING,
  PIN_CMD,
  STOP_DATE,
} from "./clientLibraries";

/*
  Migration guide for the legacy Python client (T39): what changes, the
  codemod, the compatibility check, and how to go back. The old package
  prints the same warning on import.
*/
const MONO = "ui-monospace, Menlo, monospace";

function Step({ n, title, children }) {
  return (
    <Box>
      <Typography sx={{ typography: "s1", fontWeight: 600, mb: 0.75 }}>
        {`${n}. ${title}`}
      </Typography>
      {children}
    </Box>
  );
}

Step.propTypes = {
  n: PropTypes.number,
  title: PropTypes.string,
  children: PropTypes.node,
};

export default function ClientMigrationDrawer({ open, onClose, onMigrated }) {
  const cell = {
    typography: "s2",
    py: 0.875,
    px: 1,
    borderBottom: 1,
    borderColor: "divider",
    verticalAlign: "top",
    textAlign: "left",
  };
  return (
    <SideDrawer open={open} onClose={onClose} width={760}>
      <Box sx={{ height: "100%", display: "flex", flexDirection: "column" }}>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            px: 2.5,
            py: 1.75,
            borderBottom: 1,
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Box flex={1} minWidth={0}>
            <Typography noWrap sx={{ typography: "m3", fontWeight: 600 }}>
              Move off the legacy Python client
            </Typography>
            <Typography
              noWrap
              sx={{ typography: "s2", color: "text.secondary" }}
            >
              {`futureagi-legacy → futureagi · fixes stop ${STOP_DATE}`}
            </Typography>
          </Box>
          <IconButton size="small" onClick={onClose} aria-label="Close">
            <Iconify icon="solar:close-linear" width={20} />
          </IconButton>
        </Stack>

        <Stack
          spacing={3}
          sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2.5 }}
        >
          <Box>
            <Typography
              sx={{ typography: "s3", color: "text.tertiary", mb: 0.5 }}
            >
              Printed on import
            </Typography>
            <CodeBlock code={IMPORT_WARNING} wrap />
          </Box>

          <Step n={1} title="What changes">
            <Box
              component="table"
              sx={{ width: 1, borderCollapse: "collapse" }}
            >
              <Box component="thead">
                <Box component="tr">
                  {["", "Old", "New"].map((h) => (
                    <Box
                      component="th"
                      key={h || "what"}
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
                {CALL_CHANGES.map((c) => (
                  <Box component="tr" key={c.what}>
                    <Box
                      component="td"
                      sx={{ ...cell, color: "text.secondary", width: 130 }}
                    >
                      {c.what}
                    </Box>
                    <Box component="td" sx={{ ...cell, fontFamily: MONO }}>
                      {c.old}
                    </Box>
                    <Box component="td" sx={{ ...cell, fontFamily: MONO }}>
                      {c.next}
                    </Box>
                  </Box>
                ))}
              </Box>
            </Box>
          </Step>

          <Step n={2} title="Run the codemod">
            <CodeBlock code={CODEMOD_CMD} />
            <Typography
              sx={{ typography: "s3", color: "text.tertiary", mt: 1 }}
            >
              Repo files only · unmapped calls listed
            </Typography>
          </Step>

          <Step n={3} title="Check compatibility">
            <CodeBlock code={CHECK_CMD} />
            <Box sx={{ mt: 1 }}>
              <CodeBlock code={CHECK_OUTPUT} />
            </Box>
          </Step>

          <Step n={4} title="Rolling back">
            <Typography sx={{ typography: "s2", color: "text.secondary" }}>
              {`Re-pin to roll back · works until ${STOP_DATE}`}
            </Typography>
            <Box sx={{ mt: 1 }}>
              <CodeBlock code={PIN_CMD} />
            </Box>
          </Step>
        </Stack>

        <Stack
          direction="row"
          alignItems="center"
          spacing={1.5}
          sx={{
            pl: 2.5,
            pr: 9,
            py: 1.5,
            borderTop: 1,
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Typography
            sx={{ typography: "s3", color: "text.secondary", flex: 1 }}
          >
            Not affected: traceAI, agent learning kit, gateway
          </Typography>
          <Button
            size="small"
            variant="contained"
            color="primary"
            onClick={() => {
              onMigrated();
              onClose();
            }}
          >
            Mark as migrated
          </Button>
        </Stack>
      </Box>
    </SideDrawer>
  );
}

ClientMigrationDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  onMigrated: PropTypes.func.isRequired,
};
