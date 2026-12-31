import React from "react";
import PropTypes from "prop-types";
import FormControlLabel from "@mui/material/FormControlLabel";
import Section from "src/components/section";
import Stack from "@mui/material/Stack";
import Switch from "@mui/material/Switch";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import GatewayCacheSetupNotice from "../components/GatewayCacheSetupNotice";

import { CACHE_SCOPE } from "./cacheScope";
import {
  SAME_WORDS_HELP,
  SAME_WORDS_LABEL,
  SAME_WORDS_NEEDS,
  withoutBadThreshold,
} from "./sameWords";

// Cache in the org config editor: the org cache settings the gateway applies —
// whether this org's responses are cached, for how long, and whether the same
// words written another way count as the same question.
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
      : null;

  const change = (patch) => {
    const next = { ...config, ...patch };
    if (next.semantic && typeof next.semantic === "object")
      next.semantic = withoutBadThreshold(next.semantic);
    onChange(next);
  };

  return (
    <Section variant="panel">
      <Stack spacing={2}>
        <GatewayCacheSetupNotice gatewayCacheEnabled={gatewayCacheEnabled} />
        <Stack spacing={0.25}>
          <Typography typography="m3" component="h3">
            Response cache
          </Typography>
          <Typography typography="s2" color="text.secondary">
            Serve a repeated request from the gateway&apos;s cache instead of
            calling the provider again. {CACHE_SCOPE}
          </Typography>
        </Stack>
        <FormControlLabel
          control={
            <Switch
              size="small"
              checked={config.enabled || false}
              disabled={disabled}
              onChange={(e) => change({ enabled: e.target.checked })}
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
              onChange={(e) => change({ default_ttl: e.target.value })}
              disabled={disabled}
              sx={{ width: 220 }}
              helperText="Seconds, or a duration such as 5m or 1h"
            />
            <Stack spacing={0.5}>
              <FormControlLabel
                control={
                  <Switch
                    size="small"
                    checked={semantic?.enabled === true}
                    disabled={disabled}
                    onChange={(e) =>
                      change({
                        semantic: { ...semantic, enabled: e.target.checked },
                      })
                    }
                  />
                }
                label={
                  <Typography typography="s1">{SAME_WORDS_LABEL}</Typography>
                }
              />
              <Typography typography="s2" color="text.secondary">
                {SAME_WORDS_HELP} {SAME_WORDS_NEEDS} Until you choose
                here, the gateway&apos;s own setting applies.
              </Typography>
            </Stack>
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
