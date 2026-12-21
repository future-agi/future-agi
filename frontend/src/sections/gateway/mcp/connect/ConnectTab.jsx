import { useMCPReleaseFeatures } from "../hooks/useMCPReleaseFeatures";
import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import IconButton from "@mui/material/IconButton";
import InputAdornment from "@mui/material/InputAdornment";
import Link from "@mui/material/Link";
import MenuItem from "@mui/material/MenuItem";
import Skeleton from "@mui/material/Skeleton";
import TextField from "@mui/material/TextField";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import { Link as RouterLink, useNavigate } from "react-router-dom";
import { paths } from "src/routes/paths";
import Iconify from "src/components/iconify";
import GatewayEmptyState from "../../components/GatewayEmptyState";
import { useGatewayConfig } from "../../providers/hooks/useGatewayConfig";
import { useGatewayContext } from "../../context/useGatewayContext";
import { reachableGatewayUrl } from "../../utils/gatewayEndpoint";
import { useGatewayAdmin } from "../../hooks/useGatewayAdmin";
import { GATEWAY_MONO } from "../../utils/fonts";
import CopyField from "../components/CopyField";
import McpIcon from "../components/McpIcon";
import SectionTitle from "../components/SectionTitle";
import { clientInstalls, isPlaceholderGatewayUrl } from "./clientInstalls";

export default function ConnectTab({ gatewayId }) {
  const navigate = useNavigate();
  const features = useMCPReleaseFeatures(gatewayId);
  const virtualServers =
    features.shown?.virtualServers ?? features.virtualServers;
  const clientOAuthOff =
    features.off?.clientOAuth === true || features.clientOAuth === false;
  const { gateway, hosted, deploymentModeConfirmed } = useGatewayContext();
  // Creating or revoking a gateway key is Owner or Admin only (the keys API's
  // is_gateway_admin); anyone else is sent to the keys they can already see.
  const { canEdit: canCreateKey } = useGatewayAdmin();
  const {
    data: config,
    isLoading,
    isError,
    refetch,
  } = useGatewayConfig(gatewayId);
  const [selected, setSelected] = useState("");
  const [client, setClient] = useState("claude-code");
  const [snippetCopied, setSnippetCopied] = useState(false);
  const servers = config?.mcp?.virtual_servers || {};
  const slug = Object.hasOwn(servers, selected)
    ? selected
    : Object.keys(servers)[0];
  // The address this browser calls the gateway at, not an internal default
  // (utils/gatewayEndpoint.js).
  const rawBaseUrl = reachableGatewayUrl(gateway?.baseUrl, {
    hosted,
    deploymentModeConfirmed,
  });
  const baseUrl = isPlaceholderGatewayUrl(rawBaseUrl) ? "" : rawBaseUrl;
  const generated = useMemo(() => {
    if (!slug || !baseUrl) return { rows: [] };
    try {
      return {
        rows: clientInstalls(baseUrl, slug, { clientOAuth: !clientOAuthOff }),
      };
    } catch (error) {
      return { rows: [], error: error.message };
    }
  }, [slug, baseUrl, clientOAuthOff]);
  if (!virtualServers) return null;
  if (isLoading)
    return (
      <Box
        role="status"
        aria-label="Loading virtual servers"
        sx={{ display: "flex", flexDirection: "column", gap: 2, maxWidth: 800 }}
      >
        <Skeleton variant="rounded" height={32} />
        <Skeleton variant="rounded" height={32} />
        <Skeleton variant="rounded" height={96} />
      </Box>
    );
  if (isError)
    return (
      <Alert
        severity="error"
        action={
          <Button variant="outlined" onClick={refetch}>
            Try again
          </Button>
        }
      >
        Could not load this organization&apos;s gateway configuration.
      </Alert>
    );
  if (!slug)
    return (
      <GatewayEmptyState
        title="Create a virtual server first"
        description={
          canCreateKey
            ? "Choose the tools and access rules on the Virtual servers tab, then return here for client setup."
            : "Ask an Owner or Admin to create a virtual server and give your key access, then return here for client setup."
        }
        actionLabel="Create virtual server"
        onAction={
          canCreateKey
            ? () => navigate(`${paths.dashboard.gateway.mcp}?tab=virtual`)
            : undefined
        }
      />
    );
  if (generated.error) return <Alert severity="error">{generated.error}</Alert>;
  if (!generated.rows.length)
    return (
      <Alert severity="info">
        The gateway URL is not configured. Set it before creating a client
        install.
      </Alert>
    );
  const requestedRow =
    generated.rows.find((item) => item.id === client) || generated.rows[0];
  const row = requestedRow?.oauthUnavailable
    ? generated.rows.find((item) => !item.oauthUnavailable) || requestedRow
    : requestedRow;
  const copySnippet = async () => {
    try {
      await navigator.clipboard.writeText(row.snippet);
      setSnippetCopied(true);
      setTimeout(() => setSnippetCopied(false), 1500);
    } catch {
      setSnippetCopied(false);
    }
  };
  return (
    <Box
      sx={{ display: "flex", flexDirection: "column", gap: 2, maxWidth: 800 }}
    >
      <SectionTitle
        title="Connect a client"
        note="Generate setup for this organization's virtual server. Nothing is installed or activated until you confirm it in your client."
      />
      {/* The page's banner says MCP is off; setup does not turn it on. */}
      {config?.mcp?.enabled !== true && (
        <Alert severity="info">These snippets do not turn MCP on.</Alert>
      )}
      {clientOAuthOff && (
        <Alert severity="info">
          Browser OAuth sign-in is disabled on this gateway (client_oauth:
          false). Use a scoped gateway API key (recommended), or ask an
          administrator to enable MCP client OAuth on the gateway.
        </Alert>
      )}
      <TextField
        select
        size="small"
        label="Virtual server"
        value={slug}
        onChange={(event) => setSelected(event.target.value)}
      >
        {Object.entries(servers).map(([id, server]) => (
          <MenuItem key={id} value={id}>
            {server.title || id}
          </MenuItem>
        ))}
      </TextField>
      <CopyField label="Gateway endpoint" value={row.endpoint} />
      <TextField
        select
        size="small"
        label="Client"
        value={row.id}
        onChange={(event) => {
          setClient(event.target.value);
          setSnippetCopied(false);
        }}
      >
        {generated.rows.map((item) => (
          <MenuItem
            key={item.id}
            value={item.id}
            disabled={Boolean(item.oauthUnavailable)}
          >
            {item.oauthUnavailable
              ? `${item.name} (requires client OAuth)`
              : item.name}
          </MenuItem>
        ))}
      </TextField>
      <Typography typography="s2" color="text.secondary">
        {row.note}
      </Typography>
      <TextField
        label="Client setup"
        multiline
        minRows={3}
        value={row.snippet}
        InputProps={{
          readOnly: true,
          sx: {
            fontFamily: GATEWAY_MONO,
            alignItems: "flex-start",
          },
          endAdornment: (
            <InputAdornment position="end" sx={{ mt: 0.5 }}>
              <Tooltip title={snippetCopied ? "Copied" : "Copy"}>
                <IconButton
                  size="small"
                  aria-label="Copy Client setup"
                  onClick={copySnippet}
                >
                  <McpIcon name={snippetCopied ? "check" : "copy"} size={16} />
                </IconButton>
              </Tooltip>
            </InputAdornment>
          ),
        }}
      />
      <Box
        sx={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 1 }}
      >
        {row.deepLink && (
          <Button
            component="a"
            href={row.deepLink}
            variant="contained"
            color="primary"
          >
            Open in {row.name}
          </Button>
        )}
        <Button
          component={RouterLink}
          to={`${paths.dashboard.gateway.mcp}?tab=playground`}
          variant="outlined"
        >
          Try a tool
        </Button>
      </Box>
      <Box>
        <SectionTitle title="Next steps" component="h3" />
        <Box
          component="ul"
          sx={{
            m: 0,
            mt: 0.5,
            pl: 2.5,
            display: "flex",
            flexDirection: "column",
            gap: 0.5,
          }}
        >
          <li>
            {canCreateKey ? (
              <Link
                component={RouterLink}
                to={`${paths.dashboard.gateway.keys}?create=1`}
                underline="always"
                typography="s1"
              >
                Create key
              </Link>
            ) : (
              <Link
                component={RouterLink}
                to={paths.dashboard.gateway.keys}
                underline="always"
                typography="s1"
              >
                View existing keys
              </Link>
            )}
          </li>
          <li>
            <Link
              component={RouterLink}
              to={paths.dashboard.skills}
              underline="always"
              typography="s1"
            >
              Use in Agent Skills
            </Link>
          </li>
          {row.docs && (
            <li>
              <Link
                href={row.docs}
                target="_blank"
                rel="noopener noreferrer"
                underline="always"
                typography="s1"
                sx={{ display: "inline-flex", alignItems: "center", gap: 0.5 }}
              >
                Client documentation
                <Iconify icon="solar:arrow-right-up-linear" width={14} />
              </Link>
            </li>
          )}
        </Box>
      </Box>
      {!canCreateKey && (
        <Typography typography="s2" color="text.secondary">
          Key creation and revocation require an Owner or Admin.
        </Typography>
      )}
      <Typography typography="s2" color="text.secondary">
        Use a key from this organization with access to the selected virtual
        server. No secret is embedded here. Configure FUTUREAGI_KEY on your
        device. Copying setup is not proof of a connected client.
      </Typography>
    </Box>
  );
}
ConnectTab.propTypes = { gatewayId: PropTypes.string };
