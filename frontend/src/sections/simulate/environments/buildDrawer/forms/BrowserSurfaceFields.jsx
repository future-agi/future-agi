import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Button,
  Chip,
  Stack,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { T12 } from "../drawerStyles";
import { ToggleRow } from "./formBits";

const VIEWPORT_PRESETS = [
  { id: "1280x800", label: "Desktop · 1280 × 800", width: 1280, height: 800 },
  { id: "1440x900", label: "Wide · 1440 × 900", width: 1440, height: 900 },
  { id: "1280x720", label: "HD · 1280 × 720", width: 1280, height: 720 },
  { id: "1024x768", label: "Compact · 1024 × 768", width: 1024, height: 768 },
];

export const MAX_BROWSER_SITES = 10;

const LOCAL_TLDS = new Set([
  "localhost",
  "internal",
  "local",
  "lan",
  "localdomain",
  "svc",
  "arpa",
  "test",
  "invalid",
  "example",
  "onion",
  "alt",
  "intranet",
  "corp",
]);
// Common two-label public suffixes that must never be entered as a bare site.
const BARE_PUBLIC_SUFFIXES = new Set([
  "co.uk",
  "org.uk",
  "gov.uk",
  "ac.uk",
  "com.au",
  "net.au",
  "org.au",
  "co.nz",
  "co.jp",
  "co.kr",
  "co.in",
  "com.br",
  "com.cn",
  "com.mx",
  "com.sg",
  "com.hk",
  "com.tw",
  "github.io",
  "appspot.com",
  "herokuapp.com",
]);
const LABEL_RE = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;
const NUMBER_LABEL_RE = /^(?:[0-9]+|0x[0-9a-f]*)$/;
const IPV4_RE = /^\d{1,3}(?:\.\d{1,3}){3}$/;

export function isValidPublicSitePattern(raw) {
  if (typeof raw !== "string") return false;
  const trimmed = raw.trim();
  if (!trimmed || trimmed.length > 253) return false;
  // Reject wildcards, trailing dots, schemes, paths, ports, credentials, and whitespace.
  if (
    trimmed.startsWith("*.") ||
    trimmed.includes("*") ||
    trimmed.endsWith(".") ||
    trimmed.includes("..") ||
    /[\s/:@?#]/.test(trimmed)
  ) {
    return false;
  }
  let host;
  try {
    // Runs standard URL/UTS-46 IDNA validation (rejects invalid IDN and punycode).
    host = new URL(`http://${trimmed}`).hostname.toLowerCase();
  } catch {
    return false;
  }
  if (!host || host.length > 253 || !host.includes(".") || host.endsWith(".")) {
    return false;
  }
  if (IPV4_RE.test(host) || host.includes(":")) return false;
  if (BARE_PUBLIC_SUFFIXES.has(host)) return false;
  const labels = host.split(".");
  if (labels.length < 2) return false;
  if (!labels.every((label) => LABEL_RE.test(label))) return false;
  // Reject malformed punycode labels like xn-- or xn--zz that fail decoding.
  if (labels.some((label) => label.startsWith("xn--") && label.length <= 4)) {
    return false;
  }
  const last = labels[labels.length - 1];
  if (NUMBER_LABEL_RE.test(last) || LOCAL_TLDS.has(last)) return false;
  return true;
}

export function validateFirstPageUrl(raw, allowedSites = []) {
  const trimmed = String(raw || "").trim();
  if (!trimmed) return "";
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return "Must start with http:// or https://";
    }
    if (parsed.username || parsed.password) {
      return "Start URL must not include username or password credentials";
    }
    if (parsed.port) {
      const isDefaultPort =
        (parsed.protocol === "http:" && parsed.port === "80") ||
        (parsed.protocol === "https:" && parsed.port === "443");
      if (!isDefaultPort) {
        return "Start URL must use the default port (80 for http, 443 for https)";
      }
    }
    const host = parsed.hostname.toLowerCase();
    if (!isValidPublicSitePattern(host)) {
      return "Enter a valid public website domain (IP addresses, wildcards, and internal hosts are blocked)";
    }
    if (Array.isArray(allowedSites) && allowedSites.length > 0) {
      const normalizedAllowed = allowedSites
        .map((s) => String(s || "").trim().toLowerCase().replace(/\.$/, ""))
        .filter(Boolean);
      if (normalizedAllowed.length > 0 && !normalizedAllowed.includes(host)) {
        return `Start URL host (${host}) must match one of the allowed sites`;
      }
    }
    return "";
  } catch {
    return "Enter a valid http:// or https:// URL";
  }
}

function FieldGroup({ label, hint, children }) {
  return (
    <Box>
      <Typography sx={{ ...T12, fontWeight: 600, color: "text.primary", mb: 0.5 }}>
        {label}
      </Typography>
      {children}
      {hint ? (
        <Typography sx={{ fontSize: 11, color: "text.secondary", mt: 0.5 }}>
          {hint}
        </Typography>
      ) : null}
    </Box>
  );
}

FieldGroup.propTypes = {
  label: PropTypes.string.isRequired,
  hint: PropTypes.string,
  children: PropTypes.node.isRequired,
};

/**
 * Browser & Computer-Use sandbox settings embedded inside the existing Connect drawer.
 */
export default function BrowserSurfaceFields({ value, onChange }) {
  const state = value || {
    enabled: false,
    worksBy: "page",
    viewport: { width: 1280, height: 800 },
    firstPage: "",
    allowedSitesText: "",
    localWorld: true,
    readOnlyWrites: true,
  };

  const [siteInput, setSiteInput] = useState("");
  const [siteError, setSiteError] = useState("");

  const patch = (next) => onChange({ ...state, ...next });
  const currentPreset = `${state.viewport?.width || 1280}x${state.viewport?.height || 800}`;

  const allowedSites = String(state.allowedSitesText || "")
    .split(/[\n,]+/)
    .map((s) => s.trim().toLowerCase())
    .filter(Boolean);

  const firstPageError = validateFirstPageUrl(
    state.firstPage,
    state.localWorld ? [] : allowedSites,
  );

  const handleAddSite = () => {
    const cleaned = siteInput.trim().toLowerCase();
    if (!cleaned) return;
    if (!isValidPublicSitePattern(cleaned)) {
      setSiteError("Enter a public host name like app.example.com (no wildcards, ports, or internal hosts)");
      return;
    }
    if (allowedSites.includes(cleaned)) {
      setSiteInput("");
      setSiteError("");
      return;
    }
    if (allowedSites.length >= MAX_BROWSER_SITES) {
      setSiteError(`At most ${MAX_BROWSER_SITES} allowed sites can be configured`);
      return;
    }
    patch({ allowedSitesText: [...allowedSites, cleaned].join(", ") });
    setSiteInput("");
    setSiteError("");
  };

  const handleRemoveSite = (site) => {
    patch({ allowedSitesText: allowedSites.filter((s) => s !== site).join(", ") });
  };

  return (
    <Box
      data-testid="browser-surface-fields"
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1.5,
        p: 1.5,
        bgcolor: "background.neutral",
      }}
    >
      <ToggleRow
        title="Browser or computer-use sandbox"
        body={
          state.enabled
            ? state.worksBy === "screen"
              ? "Screen mode: runs a full isolated desktop with a browser and local workspace."
              : "Page mode: runs a managed browser sandbox per task with network and action controls."
            : "Off. Enable if this agent drives a web browser or desktop screen."
        }
        checked={Boolean(state.enabled)}
        onChange={(checked) => patch({ enabled: checked })}
      />

      {state.enabled ? (
        <Stack spacing={1.5} sx={{ mt: 1.5, pt: 1.5, borderTop: "1px solid", borderColor: "divider" }}>
          <FieldGroup
            label="Works by"
            hint={
              state.worksBy === "screen"
                ? "For visual computer-use agents that inspect screenshots and click by coordinates."
                : "For DOM/Playwright/Browser Use agents that navigate pages and interact with elements."
            }
          >
            <ToggleButtonGroup
              exclusive
              size="small"
              fullWidth
              value={state.worksBy || "page"}
              onChange={(_, next) => next && patch({ worksBy: next })}
              aria-label="Works by"
            >
              <ToggleButton value="page" data-testid="works-by-page">
                <Iconify icon="solar:global-linear" width={15} sx={{ mr: 0.75 }} />
                Page (Browser)
              </ToggleButton>
              <ToggleButton value="screen" data-testid="works-by-screen">
                <Iconify icon="solar:monitor-linear" width={15} sx={{ mr: 0.75 }} />
                Screen (Computer use)
              </ToggleButton>
            </ToggleButtonGroup>
          </FieldGroup>

          <FieldGroup
            label={state.worksBy === "screen" ? "Screen" : "Window"}
            hint="Fixed viewport size per task for deterministic clicks and layout."
          >
            <Stack direction="row" spacing={0.75} flexWrap="wrap" useFlexGap>
              {VIEWPORT_PRESETS.map((preset) => (
                <Chip
                  key={preset.id}
                  size="small"
                  label={preset.label}
                  color={currentPreset === preset.id ? "primary" : "default"}
                  variant={currentPreset === preset.id ? "filled" : "outlined"}
                  onClick={() => patch({ viewport: { width: preset.width, height: preset.height } })}
                />
              ))}
            </Stack>
          </FieldGroup>

          <FieldGroup
            label="First page"
            hint="Optional starting URL opened at the beginning of each task."
          >
            <TextField
              size="small"
              fullWidth
              placeholder="https://app.acme-admin.com"
              value={state.firstPage || ""}
              error={Boolean(firstPageError)}
              helperText={firstPageError || undefined}
              onChange={(e) => patch({ firstPage: e.target.value })}
              inputProps={{ "data-testid": "browser-first-page-input" }}
            />
          </FieldGroup>

          <FieldGroup
            label="Allowed sites"
            hint={`Public host names (up to ${MAX_BROWSER_SITES}) this agent is allowed to reach.`}
          >
            {allowedSites.length > 0 ? (
              <Stack direction="row" spacing={0.75} flexWrap="wrap" useFlexGap sx={{ mb: 1 }}>
                {allowedSites.map((site) => (
                  <Chip
                    key={site}
                    size="small"
                    variant="outlined"
                    label={site}
                    onDelete={() => handleRemoveSite(site)}
                  />
                ))}
              </Stack>
            ) : null}
            <Stack direction="row" spacing={1} alignItems="flex-start">
              <TextField
                size="small"
                fullWidth
                placeholder="app.example.com"
                value={siteInput}
                error={Boolean(siteError)}
                helperText={siteError || undefined}
                onChange={(e) => {
                  setSiteInput(e.target.value);
                  if (siteError) setSiteError("");
                }}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    handleAddSite();
                  }
                }}
                inputProps={{ "data-testid": "browser-allowed-sites-input" }}
              />
              <Button
                size="medium"
                variant="outlined"
                onClick={handleAddSite}
                data-testid="browser-allowed-sites-add"
                sx={{ whiteSpace: "nowrap" }}
              >
                Add site
              </Button>
            </Stack>
          </FieldGroup>

          <ToggleRow
            title="Simulated local websites"
            body="Spin up local copies of your web apps inside the sandbox and reset them cleanly between tasks."
            checked={state.localWorld !== false}
            onChange={(checked) => patch({ localWorld: checked })}
          />

          <ToggleRow
            title="Block external writes (safe read-only mode)"
            body="Blocks POST, PUT, PATCH, and DELETE requests to external websites while allowing local simulated sites."
            checked={state.readOnlyWrites !== false}
            onChange={(checked) => patch({ readOnlyWrites: checked })}
          />

          <Typography sx={{ ...T12, color: "text.secondary" }}>
            Each task runs in an isolated {state.worksBy === "screen" ? "desktop" : "browser"} session
            with full video replay, screenshots, and safety guards automatically recorded.
          </Typography>
        </Stack>
      ) : null}
    </Box>
  );
}

BrowserSurfaceFields.propTypes = {
  value: PropTypes.shape({
    enabled: PropTypes.bool,
    worksBy: PropTypes.oneOf(["page", "screen"]),
    viewport: PropTypes.shape({
      width: PropTypes.number,
      height: PropTypes.number,
    }),
    firstPage: PropTypes.string,
    allowedSitesText: PropTypes.string,
    localWorld: PropTypes.bool,
    readOnlyWrites: PropTypes.bool,
  }),
  onChange: PropTypes.func.isRequired,
};
