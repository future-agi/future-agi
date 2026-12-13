import PropTypes from "prop-types";
import { useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  Chip,
  Collapse,
  FormControlLabel,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import usePanelBuild from "../../hooks/usePanelBuild";
import { DEFAULT_SCENARIOS } from "../../panels/scenarioCountRules";
import { BTN_SX, ROW_BOX_SX, T12 } from "../drawerStyles";
import useDrawerForm from "./useDrawerForm";
import { Field, FormCard, Label, SegmentedToggle, ToggleRow } from "./formBits";
import SecretField from "./shared/SecretField";
import {
  isValidPublicSitePattern,
  validateFirstPageUrl,
} from "./BrowserSurfaceFields";

export const URL_TO_GYM_LOGIN_SECRET_ALIAS = "TARGET_SITE_LOGIN";
export const MAX_OPENAPI_BYTES = 1_048_576;
export const MAX_EXTRA_ORIGINS = 10;
export const MIN_MAX_STATES = 5;
export const MAX_MAX_STATES = 50;
export const DEFAULT_MAX_STATES = 50;

const MODE_OPTIONS = [
  { value: "auto", label: "Auto" },
  { value: "replay", label: "Replay" },
  { value: "hybrid", label: "Hybrid" },
  { value: "clone", label: "Clone" },
];

const MODE_DESCRIPTIONS = {
  auto: "Automatically picks offline replay, hybrid, or full clone based on site behavior.",
  replay: "Serves captured pages and responses directly in a sealed offline sandbox.",
  hybrid: "Combines captured pages with synthesized stateful handlers for dynamic flows.",
  clone: "Generates a standalone local replica of the website UI and backend logic.",
};

function utf8ByteLength(text) {
  return new TextEncoder().encode(String(text || "")).length;
}

function readFileAsText(file) {
  if (typeof file?.text === "function") {
    return file.text();
  }
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ""));
    reader.onerror = () => reject(reader.error || new Error("Failed to read file"));
    reader.readAsText(file);
  });
}

/**
 * Validates a URL-to-Gym target website URL: reuses `validateFirstPageUrl`
 * (public multi-label domain, no IP literals/localhost/internal hosts, default
 * port, no embedded credentials) and additionally requires `https://`.
 */
export function validateWebsiteUrl(raw) {
  const trimmed = String(raw || "").trim();
  if (!trimmed) return "";
  let parsed;
  try {
    parsed = new URL(trimmed);
  } catch {
    return "Enter a valid https:// website URL";
  }
  if (parsed.protocol !== "https:") {
    return "Website URL must start with https://";
  }
  return validateFirstPageUrl(trimmed);
}

export function clampMaxStates(raw) {
  const parsed = Number.parseInt(String(raw ?? "").trim(), 10);
  if (!Number.isFinite(parsed)) return DEFAULT_MAX_STATES;
  return Math.min(MAX_MAX_STATES, Math.max(MIN_MAX_STATES, parsed));
}

export function parseExtraOrigins(raw) {
  const items = [];
  const seen = new Set();
  const invalid = [];
  for (const part of String(raw || "").split(/[\n,]+/)) {
    const cleaned = part.trim().toLowerCase();
    if (!cleaned) continue;
    if (!isValidPublicSitePattern(cleaned)) {
      invalid.push(cleaned);
      continue;
    }
    if (!seen.has(cleaned)) {
      seen.add(cleaned);
      items.push(cleaned);
    }
  }
  return { items, invalid };
}

/**
 * Website URL (URL-to-Gym) build form: captures an authorized live website
 * into a sealed, RL-ready offline environment.
 */
export default function UrlToGymForm({ onBusyChange }) {
  const build = usePanelBuild();
  const [form, set] = useDrawerForm(
    {
      name: "",
      url: "",
      mode: "auto",
      authCredential: "",
      openapiSpec: "",
      authorizationAttested: false,
      extraOriginsText: "",
      maxStatesInput: String(DEFAULT_MAX_STATES),
      targetIsTestTenant: false,
      scenarioCount: DEFAULT_SCENARIOS,
    },
    build,
  );
  const [advancedOpen, setAdvancedOpen] = useState(false);
  const [openapiFileError, setOpenapiFileError] = useState("");
  const [uploadedFileName, setUploadedFileName] = useState("");
  const fileInputRef = useRef(null);

  const {
    name,
    url,
    mode,
    authCredential,
    openapiSpec,
    authorizationAttested,
    extraOriginsText,
    maxStatesInput,
    targetIsTestTenant,
    scenarioCount,
  } = form;

  const trimmedAuth = authCredential.trim();
  const hasAuthCredential = Boolean(trimmedAuth);
  const effectiveTestTenant = hasAuthCredential && Boolean(targetIsTestTenant);

  const urlError = validateWebsiteUrl(url);
  const openapiBytes = utf8ByteLength(openapiSpec);
  const openapiSizeError =
    openapiBytes > MAX_OPENAPI_BYTES
      ? `OpenAPI spec must be 1 MiB (1,048,576 bytes) or smaller (currently ${openapiBytes.toLocaleString()} bytes).`
      : "";
  const openapiError = openapiFileError || openapiSizeError || null;

  const extraOriginsParsed = parseExtraOrigins(extraOriginsText);
  const extraOriginsError = extraOriginsParsed.invalid.length
    ? `Invalid origin${extraOriginsParsed.invalid.length > 1 ? "s" : ""}: ${extraOriginsParsed.invalid.join(", ")}. Enter public host names like cdn.example.com.`
    : extraOriginsParsed.items.length > MAX_EXTRA_ORIGINS
      ? `At most ${MAX_EXTRA_ORIGINS} extra origins can be configured.`
      : null;

  const clampedMaxStates = clampMaxStates(maxStatesInput);
  const maxStatesTrimmed = String(maxStatesInput ?? "").trim();
  const maxStatesParsed = Number.parseInt(maxStatesTrimmed, 10);
  const maxStatesClampedNote =
    maxStatesTrimmed &&
    (!Number.isFinite(maxStatesParsed) || maxStatesParsed !== clampedMaxStates)
      ? `Between ${MIN_MAX_STATES} and ${MAX_MAX_STATES}. Will use ${clampedMaxStates}.`
      : `Maximum page states to capture (${MIN_MAX_STATES} to ${MAX_MAX_STATES}, default ${DEFAULT_MAX_STATES}).`;

  const missing = !url.trim()
    ? "Add an https:// website URL"
    : urlError ||
      openapiError ||
      extraOriginsError ||
      (!authorizationAttested
        ? "Confirm that you own or are authorized to test this website"
        : null);

  const handleAuthChange = (nextValue) => {
    set("authCredential")(nextValue);
    if (!String(nextValue || "").trim() && targetIsTestTenant) {
      set("targetIsTestTenant")(false);
    }
  };

  const handleOpenApiTextChange = (nextValue) => {
    if (openapiFileError) setOpenapiFileError("");
    if (uploadedFileName) setUploadedFileName("");
    set("openapiSpec")(nextValue);
  };

  const handleOpenApiFileChange = async (event) => {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (!file) return;
    if (typeof file.size === "number" && file.size > MAX_OPENAPI_BYTES) {
      setOpenapiFileError(
        `File "${file.name}" exceeds the 1 MiB (1,048,576 bytes) OpenAPI spec limit.`,
      );
      setUploadedFileName("");
      return;
    }
    try {
      const text = await readFileAsText(file);
      const bytes = utf8ByteLength(text);
      if (bytes > MAX_OPENAPI_BYTES) {
        setOpenapiFileError(
          `File "${file.name}" exceeds the 1 MiB (1,048,576 bytes) OpenAPI spec limit.`,
        );
        setUploadedFileName("");
        return;
      }
      setOpenapiFileError("");
      setUploadedFileName(file.name);
      set("openapiSpec")(text);
    } catch {
      setOpenapiFileError(`Could not read "${file.name}".`);
      setUploadedFileName("");
    }
  };

  const handleRemoveOrigin = (originToRemove) => {
    const remaining = extraOriginsParsed.items.filter(
      (origin) => origin !== originToRemove,
    );
    set("extraOriginsText")(remaining.join(", "));
  };

  const buildSource = () => ({
    kind: "website",
    provider: "website",
    displayName: name.trim(),
    url: url.trim(),
    mode,
    authCredential: trimmedAuth,
    authSecretAlias: hasAuthCredential ? URL_TO_GYM_LOGIN_SECRET_ALIAS : "",
    openapiSpec: openapiSpec.trim(),
    extraOrigins: extraOriginsParsed.items,
    maxStates: clampedMaxStates,
    captureWritePolicy: effectiveTestTenant ? "sandbox_tenant" : "block",
    authorizationAttested: Boolean(authorizationAttested),
    targetIsTestTenant: effectiveTestTenant,
    scenarioCount: Number(scenarioCount) || undefined,
  });

  return (
    <FormCard
      intro="Capture an authorized live website into a sealed, RL-ready offline environment. Read-only capture is enforced by default."
      build={build}
      scenarioCount={scenarioCount}
      onScenarioCount={set("scenarioCount")}
      canRun={!missing}
      blockedReason="Add a public https:// website URL and confirm authorization to test it, then run preflight."
      onRun={() => build.runPreflight(buildSource())}
      hint={missing}
      onBusyChange={onBusyChange}
    >
      <Field
        label="Website URL"
        required
        mono
        value={url}
        onChange={set("url")}
        placeholder="https://app.acme.com"
        error={urlError || null}
        helper="Public https:// website URL to capture into a sealed offline environment."
        inputProps={{ "data-testid": "url-to-gym-url-input" }}
      />

      <Field
        label="Name (optional)"
        value={name}
        onChange={set("name")}
        placeholder="Acme support portal"
        helper="Defaults to the website host name if left blank."
      />

      <Box>
        <Label>Build mode</Label>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.25}
          flexWrap="wrap"
          useFlexGap
          sx={{ mt: 0.75 }}
        >
          <Box data-testid="url-to-gym-mode">
            <SegmentedToggle
              label="Build mode"
              value={mode}
              onChange={set("mode")}
              options={MODE_OPTIONS}
            />
          </Box>
          <Typography sx={{ ...T12, color: "text.secondary" }}>
            {MODE_DESCRIPTIONS[mode]}
          </Typography>
        </Stack>
      </Box>

      <SecretField
        label="Site login credential (optional)"
        value={authCredential}
        onChange={handleAuthChange}
        placeholder='{"username":"qa@acme.com","password":"..."} or username:password'
        helper={`Stored write-only under ${URL_TO_GYM_LOGIN_SECRET_ALIAS} (purpose: target_site_login). Accepts JSON credentials or a username/password secret.`}
      />

      <Box>
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          spacing={1}
          sx={{ mb: 0.5 }}
        >
          <Typography component="label" sx={{ ...T12, fontWeight: 600 }}>
            OpenAPI spec (optional)
          </Typography>
          <Stack direction="row" spacing={0.75} alignItems="center">
            {uploadedFileName ? (
              <Chip
                size="small"
                variant="outlined"
                label={uploadedFileName}
                onDelete={() => {
                  setUploadedFileName("");
                  setOpenapiFileError("");
                  set("openapiSpec")("");
                }}
              />
            ) : null}
            <Button
              size="small"
              variant="outlined"
              onClick={() => fileInputRef.current?.click()}
              startIcon={
                <Iconify icon="solar:upload-minimalistic-linear" width={14} />
              }
              data-testid="url-to-gym-openapi-upload-btn"
              sx={BTN_SX}
            >
              Upload .json / .yaml
            </Button>
            <input
              ref={fileInputRef}
              type="file"
              accept=".json,.yaml,.yml,application/json,application/x-yaml,text/yaml"
              onChange={handleOpenApiFileChange}
              style={{ display: "none" }}
              data-testid="url-to-gym-openapi-file-input"
            />
          </Stack>
        </Stack>
        <Field
          multiline
          minRows={3}
          mono
          value={openapiSpec}
          onChange={handleOpenApiTextChange}
          placeholder="Paste OpenAPI 3.x JSON or YAML (up to 1 MiB)"
          error={openapiError}
          helper="Optional API schema to improve stateful handler synthesis (max 1 MiB)."
          inputProps={{
            "aria-label": "OpenAPI spec (optional)",
            "data-testid": "url-to-gym-openapi-input",
          }}
        />
      </Box>

      <Box sx={{ ...ROW_BOX_SX, px: 1.5, py: 0.75 }}>
        <FormControlLabel
          control={
            <Checkbox
              size="small"
              checked={Boolean(authorizationAttested)}
              onChange={(e) => set("authorizationAttested")(e.target.checked)}
              inputProps={{
                "data-testid": "url-to-gym-attestation-checkbox",
              }}
            />
          }
          label={
            <Typography sx={{ ...T12, fontWeight: 500 }}>
              I own or am authorized to test this website
              <Box component="span" sx={{ color: "error.main", ml: 0.5 }}>
                *
              </Box>
            </Typography>
          }
        />
      </Box>

      <Box>
        <Button
          size="small"
          variant="text"
          color="inherit"
          onClick={() => setAdvancedOpen((prev) => !prev)}
          endIcon={
            <Iconify
              icon={
                advancedOpen
                  ? "solar:alt-arrow-up-linear"
                  : "solar:alt-arrow-down-linear"
              }
              width={14}
            />
          }
          aria-expanded={advancedOpen}
          data-testid="url-to-gym-advanced-toggle"
          sx={{ ...BTN_SX, color: "text.secondary" }}
        >
          Advanced capture settings
        </Button>

        <Collapse in={advancedOpen}>
          <Stack
            spacing={1.5}
            sx={{
              ...ROW_BOX_SX,
              mt: 1,
              p: 1.5,
              bgcolor: "background.neutral",
            }}
          >
            <Box>
              <Field
                label="Extra origins (optional)"
                mono
                value={extraOriginsText}
                onChange={set("extraOriginsText")}
                placeholder="cdn.acme.com, api.acme.com"
                error={extraOriginsError}
                helper={`Comma-separated public host names (max ${MAX_EXTRA_ORIGINS}) captured alongside the primary website.`}
                inputProps={{
                  "data-testid": "url-to-gym-extra-origins-input",
                }}
              />
              {extraOriginsParsed.items.length > 0 ? (
                <Stack
                  direction="row"
                  spacing={0.75}
                  flexWrap="wrap"
                  useFlexGap
                  sx={{ mt: 1 }}
                >
                  {extraOriginsParsed.items.map((origin) => (
                    <Chip
                      key={origin}
                      size="small"
                      variant="outlined"
                      label={origin}
                      onDelete={() => handleRemoveOrigin(origin)}
                    />
                  ))}
                </Stack>
              ) : null}
            </Box>

            <Field
              label="Max states"
              mono
              value={maxStatesInput}
              onChange={(raw) => {
                const digits = String(raw || "").replace(/\D/g, "").slice(0, 3);
                set("maxStatesInput")(digits);
              }}
              placeholder={String(DEFAULT_MAX_STATES)}
              helper={maxStatesClampedNote}
              inputProps={{
                inputMode: "numeric",
                "data-testid": "url-to-gym-max-states-input",
                onBlur: () => {
                  const normalized = String(clampedMaxStates);
                  if (maxStatesInput !== normalized) {
                    set("maxStatesInput")(normalized);
                  }
                },
              }}
            />

            <Box data-testid="url-to-gym-sandbox-tenant-toggle">
              <ToggleRow
                title="Sandbox test-tenant writes"
                body={
                  hasAuthCredential
                    ? "Only enable against a dedicated test tenant; production writes stay blocked by default."
                    : "Requires a site login credential above. Only enable against a dedicated test tenant; production writes stay blocked by default."
                }
                checked={effectiveTestTenant}
                disabled={!hasAuthCredential}
                onChange={(checked) => set("targetIsTestTenant")(checked)}
              />
            </Box>

            {effectiveTestTenant ? (
              <Alert severity="warning">
                Write requests will be permitted during capture against this
                dedicated test tenant.
              </Alert>
            ) : null}
          </Stack>
        </Collapse>
      </Box>
    </FormCard>
  );
}

UrlToGymForm.propTypes = {
  onBusyChange: PropTypes.func,
};
