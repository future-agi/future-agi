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

const INTERNAL_SUFFIXES = [
  ".internal",
  ".local",
  ".localhost",
  ".home.arpa",
  ".intranet",
  ".corp",
  ".lan",
];
const EXACT_HOST_RE =
  /^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z]{2,63}|xn--[a-z0-9-]{1,59})$/;
const IPV4_RE = /^\d{1,3}(?:\.\d{1,3}){3}$/;

export function isValidPublicSitePattern(raw) {
  const s = String(raw || "").trim().toLowerCase().replace(/\.$/, "");
  if (!s || s.length > 253) return false;
  const base = s.startsWith("*.") ? s.slice(2) : s;
  if (s.startsWith("*.") && !base.includes(".")) return false;
  if (!base || !base.includes(".") || IPV4_RE.test(base) || base.includes(":")) {
    return false;
  }
  if (INTERNAL_SUFFIXES.some((suf) => base.endsWith(suf))) return false;
  return EXACT_HOST_RE.test(base);
}

export function validateFirstPageUrl(raw) {
  const trimmed = String(raw || "").trim();
  if (!trimmed) return "";
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return "Must start with http:// or https://";
    }
    const host = parsed.hostname.toLowerCase();
    if (!isValidPublicSitePattern(host)) {
      return "Enter a valid website domain (IP addresses and internal hosts are blocked)";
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

  const firstPageError = validateFirstPageUrl(state.firstPage);

  const handleAddSite = () => {
    const cleaned = siteInput.trim().toLowerCase();
    if (!cleaned) return;
    if (!isValidPublicSitePattern(cleaned)) {
      setSiteError("Enter a domain like app.example.com or *.stripe.com");
      return;
    }
    if (allowedSites.includes(cleaned)) {
      setSiteInput("");
      setSiteError("");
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
            hint="Public domains or *.domain patterns this agent is allowed to reach."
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
                placeholder="app.example.com or *.stripe.com"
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
                size="small"
                variant="outlined"
                onClick={handleAddSite}
                data-testid="browser-allowed-sites-add"
                sx={{ whiteSpace: "nowrap", height: 40 }}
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
