import GatewayAdminOnly from "../components/GatewayAdminOnly";
import {
  moneySign,
  multiplyMoneyValues,
} from "src/sections/common/format/money";
import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { Typography, Box, Stack, Button, Alert } from "@mui/material";
import Section from "src/components/section";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import { useAnalyticsOverview } from "../analytics/hooks/useAnalyticsOverview";
import { perRequest, val } from "../utils/analyticsHelpers";
import {
  costTotal,
  EMPTY,
  formatCost,
  formatExactCost,
} from "../utils/formatters";
import { useOrgConfig, useCreateOrgConfig } from "./hooks/useOrgConfig";
import OrgConfigEditor from "../../gateway/settings/OrgConfigEditor";
import { useNavigate } from "react-router-dom";
import { paths } from "src/routes/paths";
import GatewayEmptyState from "../components/GatewayEmptyState";
import GatewayCacheSetupNotice from "../components/GatewayCacheSetupNotice";
import { CACHE_SCOPE } from "../settings/cacheScope";
import MetricStrip from "src/components/metric-strip";
import {
  gatewayCacheEnabled,
  notEnforcedReason,
  sectionEnforcement,
} from "../settings/sectionEnforcement";

// Whether this gateway runs response caching for orgs, from its own report
// (gatewayCacheEnabled), never from the org's cache.enabled: null when it
// does (nothing to say).
function cacheEnforcementText(gatewayCacheOn) {
  if (gatewayCacheOn === undefined) return "Enforcement unknown";
  if (gatewayCacheOn) return null;
  return "Off on this gateway: saved, not applied (response caching is off on this gateway)";
}

// An average is not a recorded amount, so it reads as one rounded figure: to
// the cent, or two digits of a smaller one, never "$0.00" for more than zero.
// A floor ("at least") rounds down, so that it stays one.
function roundedAverage(sum, count, isFloor) {
  const amount = Number(sum) / count;
  if (!Number.isFinite(amount) || amount <= 0) return null;
  const digits =
    amount >= 0.01 ? 2 : Math.min(20, 1 - Math.floor(Math.log10(amount)));
  const unit = 10 ** digits;
  // A hair more, so that 0.29 (28.999999999999996 cents) is 29 cents.
  const units = amount * unit + 1e-9;
  const rounded = (isFloor ? Math.floor : Math.round)(units) / unit;
  return `${isFloor ? "\u2265" : "\u2248"}\u00a0${formatExactCost(
    rounded.toFixed(digits),
  )}`;
}

// Providers > Cache: what the org's cache stores and applies, and the last
// week's cache figures. Configure cache opens the org config editor, which
// anyone can read and only an Owner or Admin can save (it gates its own
// Save & Activate); Enable cache is Owner or Admin only (useGatewayAdmin).
const CacheStatusView = ({ config, gatewayId }) => {
  if (sectionEnforcement({ data: config }, "cache") === "not_enforced") {
    return <CacheOffState config={config} />;
  }
  return <ActiveCacheStatusView config={config} gatewayId={gatewayId} />;
};

// Caching off on this gateway: one tile that says so, with the gateway's own
// reason when it gives one, and one way forward. Gateway settings list the
// organization sections this gateway runs; the console cannot turn the
// gateway's cache on.
const CacheOffState = ({ config }) => {
  const navigate = useNavigate();
  const reason = notEnforcedReason({ data: config }, "cache");
  return (
    <Stack spacing={2}>
      <GatewayCacheSetupNotice
        gatewayCacheEnabled={gatewayCacheEnabled({ data: config })}
      />
      <GatewayEmptyState
        icon="cache"
        title="Response caching is off"
        titleComponent="h2"
        description={`This gateway does not run a response cache, so no request is answered from cache.${
          reason ? ` Reason: ${reason.replace(/\.$/, "")}.` : ""
        }`}
        actionLabel="Open gateway settings"
        onAction={() => navigate(paths.dashboard.gateway.settings)}
      />
    </Stack>
  );
};

CacheOffState.propTypes = {
  config: PropTypes.object,
};

const ActiveCacheStatusView = ({ config, gatewayId }) => {
  const { canEdit } = useGatewayAdmin();
  const gatewayCacheOn = gatewayCacheEnabled({ data: config });
  const enforcementText = cacheEnforcementText(gatewayCacheOn);
  const cache = config?.cache;
  const [editorOpen, setEditorOpen] = useState(false);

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

  const {
    data: loaded,
    isError: overviewFailed,
    refetch: refetchOverview,
  } = useAnalyticsOverview({
    start: weekAgo,
    end: now,
    gatewayId,
  });
  // A failed read gives no figures: each one reads a dash, never a zero.
  const overview = overviewFailed ? undefined : loaded;

  // Compute cache hits from hit rate and total requests
  // A week with no requests has no hit rate (a dash, not 0.0%).
  const totalRequests = val(overview?.total_requests);
  const cacheHitRate = perRequest(totalRequests, val(overview?.cache_hit_rate));
  const totalCost = val(overview?.total_cost);

  let cacheHits = val(overview?.cache_hits);
  if (cacheHits == null && cacheHitRate != null && totalRequests != null) {
    cacheHits = Math.round(
      (Number(cacheHitRate) / 100) * Number(totalRequests),
    );
  } else if (cacheHits == null && totalRequests != null) {
    // No requests: no hits either, a true 0.
    if (Number(totalRequests) === 0) cacheHits = 0;
  }

  // Estimate savings: cache hits * avg cost of a request that a model answered.
  // A request that failed, or that the gateway refused, costs nothing and stands
  // for no cache hit; the API gives those as a share of all, exact up to 10,000
  // requests. A request the gateway found no price for counts 0 in the total, so
  // with some the estimate is a floor and with all of them it is unknown. The API
  // counts unpriced requests over the whole week, so the note does too. The exact
  // sum behind the rounded figure stands below it.
  let estSavings = val(overview?.cacheSavings);
  let savingsDivisor = 1;
  // A supplied unknown is authoritative. Only an absent field permits an
  // estimate; retain its exact numerator/count instead of rounding division.
  const hits = Number(cacheHits);
  const requests = Number(totalRequests);
  if (
    overview &&
    !Object.prototype.hasOwnProperty.call(overview, "cacheSavings") &&
    Number.isSafeInteger(hits) &&
    hits > 0 &&
    Number.isSafeInteger(requests) &&
    requests > 0
  ) {
    const failed = Math.round(
      (requests * (Number(val(overview.error_rate)) || 0)) / 100,
    );
    savingsDivisor = requests > hits ? requests - hits - failed : requests;
    // No request was answered by a model: there is no average to go by.
    estSavings =
      savingsDivisor > 0 ? multiplyMoneyValues(totalCost, hits) : null;
  }
  const savingsDisplay = costTotal(estSavings, {
    unpriced: overview?.total_cost?.unpriced_requests,
    requests: totalRequests,
    of: "estimate",
  });
  const averaged =
    savingsDivisor > 1 &&
    savingsDisplay.text !== EMPTY &&
    moneySign(estSavings) !== 0
      ? roundedAverage(
          estSavings,
          savingsDivisor,
          Number(overview?.total_cost?.unpriced_requests) > 0,
        )
      : null;
  const savingsSum = averaged
    ? `${hits.toLocaleString()} cache ${hits === 1 ? "hit" : "hits"} \u00d7 ${formatCost(totalCost)} total cost / ${savingsDivisor.toLocaleString()} requests${requests > hits ? " that a model answered" : ""}`
    : null;

  const servedFromCache = Number(cacheHits) > 0;

  return (
    <Stack spacing={2}>
      <GatewayCacheSetupNotice gatewayCacheEnabled={gatewayCacheOn} />
      {/* Cache config + configure button */}
      <Section
        variant="panel"
        component="section"
        data-testid="cache-configuration"
      >
        <Stack
          direction="row"
          justifyContent="space-between"
          alignItems="center"
          flexWrap="wrap"
          gap={1}
          mb={1.5}
        >
          <Typography
            component="h2"
            typography="m3"
            fontWeight="fontWeightMedium"
          >
            Cache configuration
          </Typography>
          {/* Anyone can open the editor to read; only an owner or admin can
              save there (the editor gates its own Save and activate) or
              turn the cache on. */}
          <Stack direction="row" spacing={1}>
            {!cache?.enabled && (
              <GatewayAdminOnly allowed={canEdit}>
                <Button
                  variant="outlined"
                  onClick={() => setEditorOpen(true)}
                  disabled={!canEdit}
                >
                  Enable cache
                </Button>
              </GatewayAdminOnly>
            )}
            <Button variant="outlined" onClick={() => setEditorOpen(true)}>
              Configure cache
            </Button>
          </Stack>
        </Stack>
        {/* Nothing while the figures load: they are not known to be 0 yet. */}
        {overview && (
          <Typography typography="s2" color="text.secondary" mb={1.5}>
            {servedFromCache
              ? `The gateway served ${Number(cacheHits).toLocaleString()} responses from cache in the last 7 days.`
              : "No response was served from cache in the last 7 days."}
          </Typography>
        )}
        <Typography typography="s2" color="text.secondary" mb={1.5}>
          {CACHE_SCOPE} Try it streams its answers, so it never shows a cached
          one.
        </Typography>
        {!canEdit && (
          <Typography typography="s2" color="text.secondary" mb={1.5}>
            Only an organization owner or admin can change the cache.
          </Typography>
        )}
        {/* Only what the gateway applies for an org's cache: on or off,
            default TTL, and the opt-in semantic cache toggle/threshold.
            Backend, max entries, and edge settings are never read for an
            org, so they are not shown. */}
        <Stack spacing={1}>
          <InfoLine label="Enabled" value={cache?.enabled ? "Yes" : "No"} />
          <InfoLine
            label="Default TTL"
            value={cache?.defaultTtl ?? cache?.default_ttl ?? EMPTY}
          />
          <InfoLine
            label="Semantic cache"
            value={
              cache?.semantic?.enabled === true
                ? cache?.semantic?.threshold != null
                  ? `On (threshold ${cache.semantic.threshold})`
                  : "On"
                : "Off"
            }
          />
          {enforcementText && (
            <InfoLine label="On this gateway" value={enforcementText} />
          )}
        </Stack>
      </Section>

      {/* Cache analytics */}
      <Stack spacing={1} component="section">
        <Typography component="h2" typography="m3">
          Cache performance (last 7 days)
        </Typography>
        {overviewFailed && (
          <Alert
            severity="warning"
            action={
              <Button
                variant="outlined"
                color="inherit"
                size="small"
                onClick={() => refetchOverview()}
              >
                Try again
              </Button>
            }
          >
            The cache figures for the last 7 days could not be loaded.
          </Alert>
        )}
        <MetricStrip
          wrap
          items={[
            {
              key: "hit-rate",
              label: "Cache hit rate",
              value:
                cacheHitRate != null
                  ? `${Number(cacheHitRate).toFixed(1)}%`
                  : "\u2014",
            },
            {
              key: "requests",
              label: "Total requests",
              value:
                totalRequests != null
                  ? Number(totalRequests).toLocaleString()
                  : "\u2014",
            },
            {
              key: "hits",
              label: "Cache hits",
              value:
                cacheHits != null
                  ? Number(cacheHits).toLocaleString()
                  : "\u2014",
            },
            {
              key: "savings",
              label: "Est. savings",
              value: (
                <Box component="span" title={savingsDisplay.title ?? undefined}>
                  {averaged ?? savingsDisplay.text}
                </Box>
              ),
            },
          ]}
        />
        {savingsSum && (
          <Typography typography="s2" color="text.secondary">
            Est. savings: {savingsSum}.
          </Typography>
        )}
      </Stack>

      {/* Org Config Editor Dialog — opens to Cache tab */}
      <OrgConfigEditor
        open={editorOpen}
        onClose={() => setEditorOpen(false)}
        onSave={handleSave}
        initialConfig={activeConfig || null}
        isSaving={createMutation.isPending}
        defaultTab="cache"
      />
    </Stack>
  );
};

// An org's cache backend, size, and edge settings are never read by the
// gateway; enabled, default TTL, and semantic toggle/threshold are.
const InfoLine = ({ label, value }) => (
  <Stack
    direction="row"
    spacing={2}
    alignItems="center"
    flexWrap="wrap"
    rowGap={0.5}
  >
    <Typography typography="s1" color="text.secondary" sx={{ minWidth: 140 }}>
      {label}
    </Typography>
    <Typography typography="s1">{String(value)}</Typography>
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

ActiveCacheStatusView.propTypes = {
  config: PropTypes.object,
  gatewayId: PropTypes.string,
};

export default CacheStatusView;
