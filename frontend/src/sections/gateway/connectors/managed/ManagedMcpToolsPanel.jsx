import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Divider from "@mui/material/Divider";
import InputAdornment from "@mui/material/InputAdornment";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import Iconify from "src/components/iconify";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";

import { GatewayStatusChip } from "../../components/frame";
import { GATEWAY_MONO } from "../../utils/fonts";
import TryTool from "../components/TryTool";

const ACCESS_META = {
  allow: { tone: "healthy", label: "Allow" },
  ask: { tone: "warning", label: "Ask approval" },
  deny: { tone: "error", label: "Deny" },
};

export const PERSONAL_TOOL_RUN_NOTE =
  "Test runs use shared accounts. Run this tool from your connected client.";

export default function ManagedMcpToolsPanel({
  app,
  catalogApp,
  catalogServer,
  tools = [],
  connectionScope = "workspace",
  gatewayId,
  canManage = false,
  onSignIn,
  startingSignIn = false,
}) {
  const [query, setQuery] = useState("");
  const [accessFilter, setAccessFilter] = useState("all");

  const counts = useMemo(() => {
    let allow = 0;
    let ask = 0;
    let deny = 0;
    for (const tool of tools) {
      if (tool.access === "deny") deny += 1;
      else if (tool.access === "ask") ask += 1;
      else allow += 1;
    }
    return { total: tools.length, allow, ask, deny };
  }, [tools]);

  const filteredTools = useMemo(() => {
    const q = query.trim().toLowerCase();
    return tools.filter((tool) => {
      if (accessFilter !== "all" && tool.access !== accessFilter) return false;
      if (!q) return true;
      return (
        tool.name.toLowerCase().includes(q) ||
        (tool.title || "").toLowerCase().includes(q) ||
        (tool.description || "").toLowerCase().includes(q)
      );
    });
  }, [accessFilter, query, tools]);

  const isPersonal =
    connectionScope === "personal" ||
    catalogServer?.credential_mode === "per_user";
  const canShowTryTool = Boolean(
    !isPersonal && canManage && catalogApp && catalogServer,
  );
  const virtualServersHref = `${paths.dashboard.gateway.mcp}?tab=virtual`;

  return (
    <Box
      component="section"
      aria-label={`${app.name} tools and policies`}
      data-testid="managed-mcp-tools-panel"
      sx={{
        p: 2,
        borderRadius: 1.5,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
        display: "flex",
        flexDirection: "column",
        gap: 1.5,
        minWidth: 0,
      }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          flexWrap: "wrap",
          gap: 1,
        }}
      >
        <Box>
          <Typography
            component="h2"
            typography="s1"
            fontWeight="fontWeightSemiBold"
            color="text.primary"
          >
            {`Tools & access policies (${counts.total})`}
          </Typography>
          <Typography typography="s3" color="text.secondary">
            Live tool posture enforced by your saved virtual server rules.
          </Typography>
        </Box>
        {canManage && (
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            component={RouterLink}
            href={virtualServersHref}
            data-testid="managed-tools-edit-rules-btn"
            startIcon={<Iconify icon="solar:shield-check-linear" width={14} />}
          >
            Edit tool rules
          </Button>
        )}
      </Box>

      {/* Policy summary counts + search */}
      {tools.length > 0 && (
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            flexWrap: "wrap",
            gap: 1,
          }}
        >
          <Box sx={{ display: "flex", alignItems: "center", flexWrap: "wrap", gap: 0.75 }}>
            {[
              { id: "all", label: `All (${counts.total})` },
              { id: "allow", label: `Allow (${counts.allow})` },
              { id: "ask", label: `Ask (${counts.ask})` },
              { id: "deny", label: `Deny (${counts.deny})` },
            ].map((pill) => {
              const selected = accessFilter === pill.id;
              return (
                <Button
                  key={pill.id}
                  size="small"
                  variant="outlined"
                  color={selected ? "primary" : "inherit"}
                  data-testid={`managed-tools-filter-${pill.id}`}
                  onClick={() => setAccessFilter(pill.id)}
                >
                  {pill.label}
                </Button>
              );
            })}
          </Box>
          {tools.length > 4 && (
            <TextField
              size="small"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Filter tools…"
              inputProps={{
                "aria-label": "Filter tools",
                "data-testid": "managed-tools-search-input",
              }}
              InputProps={{
                startAdornment: (
                  <InputAdornment position="start">
                    <Iconify icon="solar:magnifer-linear" width={14} />
                  </InputAdornment>
                ),
              }}
              sx={{ minWidth: 200 }}
            />
          )}
        </Box>
      )}

      {/* Tool policy list */}
      {filteredTools.length === 0 ? (
        <Typography typography="s2" color="text.secondary">
          {tools.length === 0
            ? "No tools listed for this server yet. Tools are discovered automatically when connected."
            : "No tools match your current filter."}
        </Typography>
      ) : (
        <Box
          component="ul"
          data-testid="managed-tools-list"
          sx={{
            listStyle: "none",
            m: 0,
            p: 0,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1.25,
            overflow: "hidden",
          }}
        >
          {filteredTools.map((tool, index) => {
            const meta = ACCESS_META[tool.access] || ACCESS_META.allow;
            return (
              <Box
                component="li"
                key={tool.name}
                data-testid={`managed-tool-row-${tool.name}`}
                sx={{
                  display: "flex",
                  alignItems: "flex-start",
                  justifyContent: "space-between",
                  gap: 1.5,
                  px: 1.5,
                  py: 1.25,
                  borderTop: index > 0 ? "1px solid" : 0,
                  borderColor: "divider",
                  bgcolor: "background.paper",
                }}
              >
                <Box sx={{ minWidth: 0, flex: 1 }}>
                  <Box
                    sx={{
                      display: "flex",
                      alignItems: "center",
                      flexWrap: "wrap",
                      gap: 0.75,
                    }}
                  >
                    <Typography
                      typography="s2"
                      fontWeight="fontWeightMedium"
                      color="text.primary"
                    >
                      {tool.title || tool.name}
                    </Typography>
                    {tool.title && tool.title !== tool.name && (
                      <Typography
                        component="code"
                        typography="s3"
                        color="text.secondary"
                        sx={{ fontFamily: GATEWAY_MONO }}
                      >
                        {tool.name}
                      </Typography>
                    )}
                  </Box>
                  {tool.description && (
                    <Typography
                      typography="s3"
                      color="text.secondary"
                      sx={{ mt: 0.25 }}
                    >
                      {tool.description}
                    </Typography>
                  )}
                </Box>
                <Box
                  data-testid={`managed-tool-access-${tool.name}`}
                  sx={{ flexShrink: 0 }}
                >
                  <GatewayStatusChip
                    tone={meta.tone}
                    label={meta.label}
                    showIcon={false}
                  />
                </Box>
              </Box>
            );
          })}
        </Box>
      )}

      <Divider />

      {/* Interactive runner for shared accounts, clear notice for personal accounts */}
      {isPersonal ? (
        <Alert severity="info" data-testid="managed-personal-tools-note">
          {PERSONAL_TOOL_RUN_NOTE}
        </Alert>
      ) : canShowTryTool ? (
        <Box data-testid="managed-try-tool-container">
          <TryTool
            gatewayId={gatewayId}
            app={catalogApp}
            server={catalogServer}
            canManage={canManage}
            onSignIn={onSignIn}
            startingSignIn={startingSignIn}
          />
        </Box>
      ) : (
        <Alert severity="info" data-testid="managed-tools-runner-info">
          {canManage
            ? `Connect your AI client to ${app.name} MCP above to invoke tools live.`
            : "An Owner or Admin can run shared test calls from this page."}
        </Alert>
      )}
    </Box>
  );
}

ManagedMcpToolsPanel.propTypes = {
  app: PropTypes.shape({
    id: PropTypes.string.isRequired,
    name: PropTypes.string.isRequired,
  }).isRequired,
  catalogApp: PropTypes.object,
  catalogServer: PropTypes.object,
  tools: PropTypes.arrayOf(
    PropTypes.shape({
      name: PropTypes.string.isRequired,
      title: PropTypes.string,
      description: PropTypes.string,
      access: PropTypes.oneOf(["allow", "ask", "deny"]),
    }),
  ),
  connectionScope: PropTypes.string,
  gatewayId: PropTypes.string,
  canManage: PropTypes.bool,
  onSignIn: PropTypes.func,
  startingSignIn: PropTypes.bool,
};
