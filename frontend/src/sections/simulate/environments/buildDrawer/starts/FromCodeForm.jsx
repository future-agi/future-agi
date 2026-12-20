import { useState } from "react";
import { Link as RouterLink } from "react-router-dom";
import { Box, Link, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { SegmentedToggle } from "../forms/formBits";
import { T12, T13 } from "../drawerStyles";
import { CodeBlock, LocalSteps } from "./startBits";
import {
  AGENT_PROMPT,
  BUILD_FROM_CODE_NEEDS,
  CLI_ENV_LOCATION,
  CLI_STEPS,
  MCP_ADD_CMD,
  PYTHON_BUILD_AND_RUN,
  PYTHON_BUILD_HELPER,
  RL_ENVIRONMENT_COST_NOTE,
} from "./fromCode";

const MODES = [
  { value: "cli", label: "CLI" },
  { value: "python", label: "Python SDK" },
  { value: "agent", label: "Connect with MCP" },
];

/**
 * Build from code: verified paths into cloud environment builds and runs using
 * `@future-agi/cli` (`fagi`), `futureagi` Python SDK (`>=0.9.0`), or a coding
 * agent over MCP.
 */
export default function FromCodeForm() {
  const [mode, setMode] = useState("cli");

  return (
    <Box>
      <Box sx={{ px: 2.5, pt: 2.5 }}>
        <SegmentedToggle
          label="From code"
          value={mode}
          onChange={setMode}
          options={MODES}
        />
      </Box>
      <Box sx={{ p: 2.5 }}>
        {mode === "cli" && (
          <Stack spacing={1.75}>
            <Typography sx={{ ...T12, color: "text.secondary" }}>
              {BUILD_FROM_CODE_NEEDS.cli}
            </Typography>
            <LocalSteps steps={CLI_STEPS} />
          </Stack>
        )}
        {mode === "python" && (
          <Stack spacing={1.75}>
            <Typography sx={{ ...T12, color: "text.secondary" }}>
              {BUILD_FROM_CODE_NEEDS.python}
            </Typography>
            <CodeBlock code={PYTHON_BUILD_AND_RUN} />
            <Typography sx={{ ...T12, color: "text.secondary" }}>
              {PYTHON_BUILD_HELPER}
            </Typography>
          </Stack>
        )}
        {mode === "agent" && (
          <Stack spacing={2}>
            <LocalSteps
              steps={[
                {
                  title: "Add Future AGI to your coding agent",
                  body: (
                    <>
                      Claude Code shown; Cursor, VS Code and Windsurf are in{" "}
                      <Link
                        component={RouterLink}
                        to={paths.dashboard.settings.mcpServer}
                        underline="always"
                        sx={{ color: "inherit" }}
                      >
                        Settings → MCP Server
                      </Link>
                      . Once per machine.
                    </>
                  ),
                  cmd: MCP_ADD_CMD,
                },
              ]}
            />
            <Box>
              <Typography sx={{ ...T13, fontWeight: 500, mb: 0.75 }}>
                Then ask it, in your agent&apos;s repo
              </Typography>
              <CodeBlock code={AGENT_PROMPT} wrap />
            </Box>
            <Typography sx={{ ...T12, color: "text.secondary" }}>
              Your coding agent can run the CLI commands directly with your
              personal Future AGI key, or inspect runs and failures through the
              Future AGI MCP server.
            </Typography>
          </Stack>
        )}
      </Box>
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{
          px: 2.5,
          py: 1.5,
          borderTop: "1px solid",
          borderColor: "divider",
        }}
      >
        <Iconify
          icon="solar:cloud-check-linear"
          width={14}
          sx={{ color: "text.secondary", flexShrink: 0 }}
        />
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography sx={{ ...T12, color: "text.secondary" }}>
            {CLI_ENV_LOCATION}
          </Typography>
          <Typography
            data-testid="rl-setup-cost-note"
            sx={{ ...T12, color: "text.secondary", mt: 0.5 }}
          >
            {RL_ENVIRONMENT_COST_NOTE}
          </Typography>
        </Box>
      </Stack>
    </Box>
  );
}
