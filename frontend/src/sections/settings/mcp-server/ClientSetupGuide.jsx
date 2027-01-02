import { useState, useMemo, useRef } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Chip,
  IconButton,
  InputAdornment,
  Tab,
  Tabs,
  TextField,
  Tooltip,
  Typography,
  useTheme,
} from "@mui/material";
import Section from "src/components/section";
import Iconify from "src/components/iconify";
import CodeBlock from "src/components/code-block/CodeBlock";
import { enqueueSnackbar } from "notistack";
import { copyToClipboard } from "src/utils/copyToClipboard";

TabPanel.propTypes = {
  children: PropTypes.node,
  value: PropTypes.number,
  index: PropTypes.number,
};

function TabPanel({ children, value, index }) {
  if (value !== index) return null;
  return <Box sx={{ pt: 2 }}>{children}</Box>;
}

const CODEX_LOGIN = "codex mcp login futureagi";

const STEPS = [
  {
    title: "Install",
    desc: "Click the button below or copy the config manually",
  },
  {
    title: "Authorize",
    desc: "OAuth login opens in your browser automatically",
  },
  {
    title: "Start using",
    desc: "Ask your AI assistant about your evaluations, traces, and more",
  },
];

ClientSetupGuide.propTypes = {
  config: PropTypes.object,
};

export default function ClientSetupGuide({ config }) {
  const theme = useTheme();
  const [tab, setTab] = useState(0);
  const urlInputRef = useRef(null);

  // Dark mode = monochrome (white primary), Light mode = purple primary
  const accent = theme.palette.primary.main;
  const accentContrast = theme.palette.primary.contrastText;

  const mcpUrl = config?.mcp_url || "https://api.futureagi.com/mcp";

  const handleCopyUrl = async () => {
    if (await copyToClipboard(mcpUrl)) {
      enqueueSnackbar("MCP URL copied to clipboard", { variant: "success" });
      return;
    }
    urlInputRef.current?.focus();
    urlInputRef.current?.select();
    enqueueSnackbar(
      "Could not copy. Press Ctrl+C (Cmd+C on Mac) to copy the selected URL.",
      { variant: "error" },
    );
  };

  const configs = useMemo(
    () => ({
      cursor: JSON.stringify(
        { mcpServers: { futureagi: { url: mcpUrl } } },
        null,
        2,
      ),
      claudeCode: `claude mcp add futureagi --transport http "${mcpUrl}"`,
      // https://developers.openai.com/codex/mcp: one [mcp_servers.<name>] table
      // per server; a remote one needs only its url, and signs in with OAuth.
      codex: `[mcp_servers.futureagi]\nurl = "${mcpUrl}"`,
      vscode: JSON.stringify(
        { servers: { futureagi: { type: "http", url: mcpUrl } } },
        null,
        2,
      ),
      claudeDesktop: mcpUrl,
      windsurf: JSON.stringify(
        { mcpServers: { futureagi: { serverUrl: mcpUrl } } },
        null,
        2,
      ),
    }),
    [mcpUrl],
  );

  const deepLinks = useMemo(() => {
    // Cursor expects base64-encoded JSON config
    // https://cursor.com/docs/context/mcp/install-links
    const cursorConfig = btoa(JSON.stringify({ type: "http", url: mcpUrl }));

    // VS Code uses vscode:mcp/install?<url-encoded JSON with name+config>
    // https://code.visualstudio.com/api/extension-guides/ai/mcp
    const vscodeConfig = encodeURIComponent(
      JSON.stringify({ name: "futureagi", type: "http", url: mcpUrl }),
    );

    return {
      cursor: `cursor://anysphere.cursor-deeplink/mcp/install?name=futureagi&config=${cursorConfig}`,
      vscode: `vscode:mcp/install?${vscodeConfig}`,
    };
  }, [mcpUrl]);

  const handleOpenDeepLink = (url, label) => {
    window.open(url, "_self");
    enqueueSnackbar(
      `Opening ${label}... If nothing happened, make sure ${label} is installed.`,
      { variant: "info", autoHideDuration: 5000 },
    );
  };

  const handleCopyCommand = async (text, label) => {
    if (await copyToClipboard(text)) {
      enqueueSnackbar(`${label} command copied — paste it in your terminal`, {
        variant: "success",
      });
      return;
    }
    enqueueSnackbar(
      "Could not copy automatically. Copy the command manually.",
      { variant: "error" },
    );
  };

  const tabItems = [
    {
      label: "Cursor",
      icon: "simple-icons:cursor",
      filePath: "~/.cursor/mcp.json",
      code: configs.cursor,
      deepLink: deepLinks.cursor,
      actionLabel: "Open in Cursor",
      actionIcon: "solar:arrow-right-up-linear",
    },
    {
      label: "Claude Code",
      icon: "simple-icons:anthropic",
      filePath: "Run in terminal",
      code: configs.claudeCode,
      copyCommand: true,
      actionLabel: "Copy command",
      actionIcon: "solar:programming-linear",
    },
    {
      label: "Codex",
      icon: "simple-icons:openai",
      filePath: "~/.codex/config.toml",
      code: configs.codex,
      then: {
        text: "Then sign in from your terminal. Codex opens the login in your browser.",
        code: CODEX_LOGIN,
      },
    },
    {
      label: "VS Code",
      icon: "simple-icons:visualstudiocode",
      filePath: ".vscode/mcp.json",
      code: configs.vscode,
      deepLink: deepLinks.vscode,
      actionLabel: "Open in VS Code",
      actionIcon: "solar:arrow-right-up-linear",
    },
    {
      label: "Claude Desktop",
      icon: "simple-icons:anthropic",
      hint: "Add a custom connector in Settings > Connectors with this URL, then connect and sign in with OAuth:",
      filePath: "MCP server URL",
      code: configs.claudeDesktop,
    },
    {
      label: "Windsurf",
      icon: "solar:wind-linear",
      filePath: "~/.codeium/windsurf/mcp_config.json",
      code: configs.windsurf,
    },
  ];

  const handleCopied = () => {
    enqueueSnackbar("Copied to clipboard", { variant: "success" });
  };

  return (
    <Section variant="panel" sx={{ p: 3, mb: 3 }}>
      {/* Header */}
      <Typography
        sx={{
          typography: "m2",
          fontWeight: "fontWeightSemiBold",
          color: "text.primary",
          mb: 0.5,
        }}
      >
        Connect your IDE
      </Typography>
      <Typography sx={{ typography: "s1", color: "text.secondary", mb: 2.5 }}>
        All you need is this URL. Authentication happens automatically via
        OAuth. Your assistant sees the most used tools and searches for the
        rest. Add <code>?toolsets=all</code> to the URL to list every tool, or{" "}
        <code>?read_only=true</code> so that it can&apos;t change data.
      </Typography>

      {/* MCP URL */}
      <TextField
        value={mcpUrl}
        inputRef={urlInputRef}
        fullWidth
        size="small"
        InputProps={{
          readOnly: true,
          sx: {
            fontFamily: "monospace",
            fontSize: 11,
            bgcolor: "background.neutral",
          },
          endAdornment: (
            <InputAdornment position="end">
              <Tooltip title="Copy URL">
                <IconButton
                  size="small"
                  aria-label="Copy URL"
                  onClick={handleCopyUrl}
                >
                  <Iconify icon="solar:copy-linear" width={14} />
                </IconButton>
              </Tooltip>
            </InputAdornment>
          ),
        }}
        sx={{ maxWidth: 560, mb: 3 }}
      />

      {/* How it works — 3 steps */}
      <Box sx={{ display: "flex", gap: 2, mb: 3, flexWrap: "wrap" }}>
        {STEPS.map((step, i) => (
          <Box
            key={i}
            sx={{
              flex: "1 1 160px",
              display: "flex",
              alignItems: "flex-start",
              gap: 1.5,
              p: 1.5,
              borderRadius: 1,
              border: "1px solid",
              borderColor: "divider",
            }}
          >
            <Box
              sx={{
                width: 28,
                height: 28,
                borderRadius: "50%",
                bgcolor: accent,
                color: accentContrast,
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                flexShrink: 0,
                fontSize: 11,
                fontWeight: 600,
              }}
            >
              {i + 1}
            </Box>
            <Box>
              <Typography
                sx={{
                  typography: "s1",
                  fontWeight: "fontWeightSemiBold",
                  color: "text.primary",
                  lineHeight: 1.3,
                }}
              >
                {step.title}
              </Typography>
              <Typography
                sx={{
                  typography: "s2",
                  color: "text.secondary",
                  lineHeight: 1.4,
                  mt: 0.25,
                }}
              >
                {step.desc}
              </Typography>
            </Box>
          </Box>
        ))}
      </Box>

      {/* IDE Tabs */}
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          borderBottom: 1,
          borderColor: "divider",
        }}
      >
        <Tabs
          value={tab}
          onChange={(_, v) => setTab(v)}
          sx={{
            boxShadow: "none",
            "& .MuiTab-root": {
              gap: 0.75,
            },
          }}
        >
          {tabItems.map((item, i) => (
            <Tab
              key={i}
              icon={<Iconify icon={item.icon} width={14} />}
              iconPosition="start"
              label={item.label}
            />
          ))}
        </Tabs>
        <Chip
          icon={<Iconify icon="solar:shield-check-linear" width={13} />}
          label="OAuth 2.0"
          size="small"
          color="success"
          variant="outlined"
          sx={{ mr: 1 }}
        />
      </Box>

      {tabItems.map((item, i) => (
        <TabPanel key={i} value={tab} index={i}>
          {/* One-click install banner */}
          {(item.deepLink || item.copyCommand) && (
            <Alert
              severity="info"
              icon={<Iconify icon={item.icon} width={22} />}
              sx={{
                mb: 2,
                alignItems: "center",
                flexWrap: "wrap",
                rowGap: 1,
                pr: "calc(var(--fa-fab-inset, 0px) + 16px)",
              }}
              action={
                <Button
                  variant="contained"
                  color="primary"
                  size="small"
                  startIcon={<Iconify icon={item.actionIcon} width={14} />}
                  onClick={() =>
                    item.deepLink
                      ? handleOpenDeepLink(item.deepLink, item.label)
                      : handleCopyCommand(item.code, item.label)
                  }
                  sx={{ flexShrink: 0 }}
                >
                  {item.actionLabel}
                </Button>
              }
            >
              <Typography
                sx={{
                  typography: "s1",
                  fontWeight: "fontWeightSemiBold",
                  color: "text.primary",
                }}
              >
                {item.deepLink
                  ? `One-click install for ${item.label}`
                  : "Run this command in your terminal"}
              </Typography>
              <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                {item.deepLink
                  ? `This will open ${item.label} and add Future AGI as an MCP server automatically.`
                  : "This registers Future AGI as an MCP server in Claude Code."}
              </Typography>
            </Alert>
          )}

          {/* Manual config */}
          <Typography
            sx={{
              typography: "s2",
              color: "text.disabled",
              mb: 0.5,
              fontWeight: "fontWeightMedium",
            }}
          >
            {item.hint ||
              (item.deepLink || item.copyCommand
                ? "Or add manually:"
                : "Add to your config file:")}
          </Typography>
          <Typography
            sx={{
              typography: "s2",
              color: "text.disabled",
              mb: 1,
              fontFamily: "monospace",
              fontSize: 11,
            }}
          >
            {item.filePath}
          </Typography>
          <CodeBlock
            code={item.code}
            label={`${item.label} setup`}
            ariaLabel="Copy"
            onCopy={handleCopied}
          />
          {item.then && (
            <>
              <Typography
                sx={{ typography: "s2", color: "text.secondary", mt: 2, mb: 1 }}
              >
                {item.then.text}
              </Typography>
              <CodeBlock
                code={item.then.code}
                label={`${item.label} login command`}
                ariaLabel="Copy"
                onCopy={handleCopied}
              />
            </>
          )}
        </TabPanel>
      ))}
    </Section>
  );
}
