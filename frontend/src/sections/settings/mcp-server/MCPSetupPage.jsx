import ErrorState from "src/components/error-state";
import React from "react";
import { Box, Button, Stack, Typography, useTheme } from "@mui/material";
import SvgColor from "src/components/svg-color";
import { LoadingScreen } from "src/components/loading-screen";
import { useMCPConfig } from "src/api/mcp";
import ClientSetupGuide from "./ClientSetupGuide";
import CodingAgentSetup from "./CodingAgentSetup";
import ToolGroupSelector from "./ToolGroupSelector";

export default function MCPSetupPage() {
  const theme = useTheme();
  const { data: config, isLoading, isError } = useMCPConfig();

  if (isLoading) {
    return <LoadingScreen sx={{ height: "100%", minHeight: "60vh" }} />;
  }

  if (isError) {
    return (
      <ErrorState
        title="Failed to load MCP server configuration"
        detail="Please try again later."
        sx={{ height: "auto", flexGrow: 0, py: 4 }}
      />
    );
  }

  return (
    <Box>
      {/* Header */}
      <Stack
        direction="row"
        justifyContent="space-between"
        alignItems="flex-start"
        mb={theme.spacing(3)}
        gap={2}
      >
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography
            sx={{
              typography: "m2",
              fontWeight: "fontWeightSemiBold",
              color: "text.primary",
            }}
          >
            MCP Server
          </Typography>
          <Typography
            sx={{
              typography: "s1",
              fontWeight: "fontWeightRegular",
              color: "text.secondary",
              mt: theme.spacing(0.5),
            }}
          >
            Give your AI coding assistant access to evaluations, datasets,
            experiments, traces, and more — directly from your IDE.
          </Typography>
        </Box>
        <Button
          variant="outlined"
          size="small"
          sx={{
            flexShrink: 0,
          }}
          onClick={() => {
            window.open(
              "https://docs.futureagi.com/docs/falcon-ai/guides/use-the-mcp-server",
              "_blank",
            );
          }}
        >
          <SvgColor
            src="/assets/icons/agent/docs.svg"
            sx={{ height: 14, width: 14, mr: 1 }}
          />
          <Typography typography="s2" fontWeight="fontWeightMedium">
            View Docs
          </Typography>
        </Button>
      </Stack>

      {/* Setup Guide (hero — URL + IDE tabs + how it works) */}
      <ClientSetupGuide config={config} />

      {/* A person's own coding agent fixing failed runs (Epoch attempts) */}
      <CodingAgentSetup />

      {/* Tool Groups */}
      <ToolGroupSelector config={config} />
    </Box>
  );
}
