import React from "react";
import PropTypes from "prop-types";
import FormControlLabel from "@mui/material/FormControlLabel";
import Section from "src/components/section";
import Stack from "@mui/material/Stack";
import Switch from "@mui/material/Switch";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import GatewayCacheSetupNotice from "../components/GatewayCacheSetupNotice";

const DEFAULT_SEMANTIC_THRESHOLD = 0.95;

// Cache in the org config editor: the org cache settings the gateway applies —
// whether this org's responses are cached, for how long, and whether the
// opt-in semantic similarity tier is enabled (plus its similarity threshold).
// Backend, max entries, disk path and edge settings are not offered: the
// gateway's own cache serves every org, so an org's values for them were
// never read. Any value an older build stored for them stays in the config:
// every change here keeps the rest of the section as it is.
//
// `disabled` is caller-controlled. Node caching being off does not disable
// editing: saved settings apply when the gateway turns response caching on.
const CacheConfigTab = ({
  cache,
  onChange,
  disabled = false,
  gatewayCacheEnabled,
}) => {
  const config = cache || {};
  const semantic =
    config.semantic && typeof config.semantic === "object"
      ? config.semantic
      : {};
  const semanticEnabled = semantic.enabled === true;

  const set = (field, value) => onChange({ ...config, [field]: value });

  const setSemantic = (patch) =>
    onChange({
      ...config,
      semantic: {
        ...semantic,
        ...patch,
      },
    });

  const handleSemanticToggle = (checked) => {
    if (checked) {
      setSemantic({
        enabled: true,
        ...(semantic.threshold == null
          ? { threshold: DEFAULT_SEMANTIC_THRESHOLD }
          : {}),
      });
      return;
    }
    setSemantic({ enabled: false });
  };

  const handleThresholdChange = (raw) => {
    if (raw === "") {
      setSemantic({ threshold: "" });
      return;
    }
    const parsed = Number(raw);
    if (Number.isFinite(parsed)) {
      setSemantic({ threshold: parsed });
    }
  };

  return (
    <Section variant="panel">
      <Stack spacing={2}>
        <GatewayCacheSetupNotice gatewayCacheEnabled={gatewayCacheEnabled} />
        <Stack spacing={0.25}>
          <Typography typography="s1" fontWeight="fontWeightMedium">
            Response cache
          </Typography>
          <Typography typography="s2" color="text.secondary">
            Serve a repeated request from the gateway&apos;s cache instead of
            calling the provider again.
          </Typography>
        </Stack>
        <FormControlLabel
          control={
            <Switch
              size="small"
              checked={config.enabled || false}
              disabled={disabled}
              onChange={(e) => set("enabled", e.target.checked)}
            />
          }
          label={<Typography typography="s1">Enable response cache</Typography>}
        />
        {config.enabled && (
          <Stack spacing={2}>
            <TextField
              size="small"
              label="Default TTL"
              value={config.default_ttl ?? config.defaultTtl ?? "5m"}
              onChange={(e) => set("default_ttl", e.target.value)}
              disabled={disabled}
              sx={{ width: 220 }}
              helperText="Seconds, or a duration such as 5m or 1h"
            />
            <Stack spacing={0.5}>
              <FormControlLabel
                control={
                  <Switch
                    size="small"
                    checked={semanticEnabled}
                    disabled={disabled}
                    onChange={(e) => handleSemanticToggle(e.target.checked)}
                  />
                }
                label={
                  <Typography typography="s1">Enable semantic cache</Typography>
                }
              />
              <Typography typography="s2" color="text.secondary">
                Off by default. When enabled, prompts with high cosine
                similarity can reuse a cached response within your organization.
              </Typography>
            </Stack>
            {semanticEnabled && (
              <TextField
                size="small"
                type="number"
                label="Similarity threshold"
                value={semantic.threshold ?? DEFAULT_SEMANTIC_THRESHOLD}
                onChange={(e) => handleThresholdChange(e.target.value)}
                disabled={disabled}
                inputProps={{ min: 0.5, max: 1, step: 0.01 }}
                sx={{ width: 220 }}
                helperText="Minimum cosine similarity (0.50 to 1.00) required for a semantic hit"
              />
            )}
          </Stack>
        )}
      </Stack>
    </Section>
  );
};

CacheConfigTab.propTypes = {
  cache: PropTypes.object,
  onChange: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
  gatewayCacheEnabled: PropTypes.bool,
};

export default CacheConfigTab;
