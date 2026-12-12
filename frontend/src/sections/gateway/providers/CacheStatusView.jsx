import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Typography,
  Box,
  Stack,
  Grid,
  Button,
  Divider,
} from "@mui/material";
import Section from "src/components/section";
import Iconify from "src/components/iconify";
import { useAnalyticsOverview } from "../analytics/hooks/useAnalyticsOverview";
import { val } from "../utils/analyticsHelpers";
import { useOrgConfig, useCreateOrgConfig } from "./hooks/useOrgConfig";
import OrgConfigEditor from "../../gateway/settings/OrgConfigEditor";

const CacheStatusView = ({ config, gatewayId }) => {
  const cache = config?.cache;
  const [editorOpen, setEditorOpen] = useState(false);
  const [editorTab] = useState(3); // Cache tab index

  const { data: activeConfig } = useOrgConfig();
  const createMutation = useCreateOrgConfig();

  const handleSave = (configData) => {
    createMutation.mutate(configData, {
      onSuccess: () => setEditorOpen(false),
    });
  };

  // Get cache hit rate from analytics
  const now = useMemo(() => new Date().toISOString(), []);
  const weekAgo = useMemo(() => {
    const d = new Date();
    d.setDate(d.getDate() - 7);
    return d.toISOString();
  }, []);

  const { data: overview } = useAnalyticsOverview({
    start: weekAgo,
    end: now,
    gatewayId,
  });

  // Compute cache hits from hit rate and total requests
  const cacheHitRate = val(overview?.cache_hit_rate);
  const totalRequests = val(overview?.total_requests);
  const totalCost = val(overview?.total_cost);

  let cacheHits = val(overview?.cache_hits);
  if (cacheHits == null && cacheHitRate != null && totalRequests != null) {
    cacheHits = Math.round(
      (Number(cacheHitRate) / 100) * Number(totalRequests),
    );
  }

  // Estimate savings: cache hits * avg cost per non-cached request
  let estSavings = val(overview?.cacheSavings);
  if (
    estSavings == null &&
    cacheHits > 0 &&
    totalCost != null &&
    totalRequests > 0
  ) {
    const nonCacheRequests = Number(totalRequests) - cacheHits;
    const avgCostPerRequest =
      nonCacheRequests > 0
        ? Number(totalCost) / nonCacheRequests
        : Number(totalCost) / Number(totalRequests);
    estSavings = cacheHits * avgCostPerRequest;
  }

  return (
    <Stack spacing={2}>
      {/* Cache config + configure button */}
      <Section variant="panel">
        <Stack
          direction="row"
          justifyContent="space-between"
          alignItems="center"
          mb={1.5}
        >
          <Typography variant="h6">Cache Configuration</Typography>
          <Button
            variant="contained"
            size="small"
            startIcon={<Iconify icon="solar:settings-linear" width={20} />}
            onClick={() => setEditorOpen(true)}
          >
            Configure Cache
          </Button>
        </Stack>
        <Stack spacing={1}>
          <InfoLine label="Enabled" value={cache?.enabled ? "Yes" : "No"} />
          <InfoLine
            label="L1 Backend"
            value={(cache?.backend || "memory").replace(/-/g, " ")}
          />
          <InfoLine
            label="Default TTL"
            value={cache?.defaultTtl ?? cache?.default_ttl ?? "\u2014"}
          />
          <InfoLine
            label="Max Entries"
            value={cache?.maxEntries ?? cache?.max_entries ?? "\u2014"}
          />
          <InfoLine
            label="Semantic Cache"
            value={
              cache?.semantic?.enabled
                ? `Enabled (${cache?.semantic?.backend || "memory"})`
                : "Disabled"
            }
          />
          <InfoLine
            label="Edge Cache"
            value={cache?.edge?.enabled ?? false ? "Enabled" : "Disabled"}
          />
        </Stack>

        {!cache?.enabled && (
          <>
            <Divider sx={{ my: 2 }} />
            <Alert severity="info" sx={{ mb: 2 }}>
              Response caching is off on this gateway. Organization cache
              settings take effect only after an operator enables the{" "}
              <Typography component="code" variant="caption">
                cache.enabled: true
              </Typography>{" "}
              block in{" "}
              <Typography component="code" variant="caption">
                agentcc-gateway/config.yaml
              </Typography>{" "}
              (copied from{" "}
              <Typography component="code" variant="caption">
                config.example.yaml
              </Typography>
              ), sets{" "}
              <Typography component="code" variant="caption">
                AGENTCC_CONFIG_PATH
              </Typography>
              , and restarts the gateway (see{" "}
              <Typography component="code" variant="caption">
                INSTALLATION.md#gateway-response-cache
              </Typography>
              ).
            </Alert>
            <Stack alignItems="center" spacing={1} sx={{ py: 1 }}>
              <Iconify
                icon="solar:refresh-linear"
                width={40}
                sx={{ color: "text.disabled" }}
              />
              <Typography
                variant="body2"
                color="text.secondary"
                textAlign="center"
              >
                Configure your organization&apos;s cache defaults so they apply
                as soon as gateway caching is enabled.
              </Typography>
              <Button
                variant="outlined"
                size="small"
                onClick={() => setEditorOpen(true)}
                startIcon={<Iconify icon="solar:add-linear" width={20} />}
              >
                Configure Org Cache
              </Button>
            </Stack>
          </>
        )}
      </Section>

      {/* Cache analytics */}
      <Section variant="panel">
        <Typography variant="h6" mb={2}>
          Cache Performance (Last 7 days)
        </Typography>
        <Grid container spacing={3}>
          <Grid item xs={6} sm={3}>
            <StatBox
              label="Cache Hit Rate"
              value={
                cacheHitRate != null
                  ? `${Number(cacheHitRate).toFixed(1)}%`
                  : "\u2014"
              }
            />
          </Grid>
          <Grid item xs={6} sm={3}>
            <StatBox
              label="Total Requests"
              value={Number(totalRequests ?? 0).toLocaleString()}
            />
          </Grid>
          <Grid item xs={6} sm={3}>
            <StatBox
              label="Cache Hits"
              value={
                cacheHits != null
                  ? Number(cacheHits).toLocaleString()
                  : "\u2014"
              }
            />
          </Grid>
          <Grid item xs={6} sm={3}>
            <StatBox
              label="Est. Savings"
              value={
                estSavings != null
                  ? `$${Number(estSavings).toFixed(2)}`
                  : "\u2014"
              }
            />
          </Grid>
        </Grid>
      </Section>

      {/* Org Config Editor Dialog — opens to Cache tab */}
      <OrgConfigEditor
        open={editorOpen}
        onClose={() => setEditorOpen(false)}
        onSave={handleSave}
        initialConfig={activeConfig || null}
        isSaving={createMutation.isPending}
        defaultTab={editorTab}
      />
    </Stack>
  );
};

const StatBox = ({ label, value }) => (
  <Box textAlign="center">
    <Typography variant="caption" color="text.secondary">
      {label}
    </Typography>
    <Typography variant="h5" fontWeight={600}>
      {value}
    </Typography>
  </Box>
);

StatBox.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
};

const InfoLine = ({ label, value }) => (
  <Stack direction="row" spacing={2}>
    <Typography variant="body2" color="text.secondary" sx={{ minWidth: 140 }}>
      {label}
    </Typography>
    <Typography variant="body2">{String(value)}</Typography>
  </Stack>
);

InfoLine.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
};

CacheStatusView.propTypes = {
  config: PropTypes.object,
  gatewayId: PropTypes.string,
};

export default CacheStatusView;
