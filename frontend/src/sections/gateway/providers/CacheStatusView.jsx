import GatewayAdminOnly from "../components/GatewayAdminOnly";
import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { Typography, Stack, Button, Alert } from "@mui/material";
import Section from "src/components/section";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import { useAnalyticsOverview } from "../analytics/hooks/useAnalyticsOverview";
import { formatUsdCents } from "src/sections/common/format/money";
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
import { SAME_WORDS_LABEL, SAME_WORDS_NEEDS } from "../settings/sameWords";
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

// The savings as an estimate reads: to the cent from one cent up, in full below.
// "At least" is cut to the cent, so that it stays true. "About" goes before it,
// because an average can be more than what the answers had cost.
function savingsText(savings) {
  const uncounted = Number(savings?.uncounted_hits) || 0;
  const { text } = costTotal(savings?.value, {
    unpriced: uncounted,
    requests: savings?.hits,
  });
  if (text === EMPTY) return EMPTY;
  const isAverage = Number(savings.averaged_hits) > 0;
  const isFloor = uncounted > 0 && !isAverage;
  let amount = formatCost(savings.value);
  if (Number(savings.value) >= 0.01)
    amount = isFloor
      ? formatExactCost(savings.value).replace(/(\.\d\d)\d+$/, "$1")
      : formatUsdCents(savings.value);
  if (isAverage) return `\u2248\u00a0${amount}`;
  return isFloor ? `\u2265\u00a0${amount}` : amount;
}

// What the figure means, and which hits it leaves out.
function savingsNote(savings) {
  const hits = Number(savings?.hits) || 0;
  const uncounted = Number(savings?.uncounted_hits) || 0;
  const notes = [];
  if (hits > uncounted)
    notes.push(
      Number(savings.averaged_hits) > 0
        ? "Est. savings is about what the cached answers cost when they were paid for: requests of the same size had different costs, so their average counts."
        : "Est. savings is what the cached answers cost when they were paid for.",
    );
  if (uncounted > 0) {
    const which =
      hits === 1
        ? "the only cache hit"
        : `${uncounted.toLocaleString()} of ${hits.toLocaleString()} cache hits`;
    notes.push(
      `${hits > uncounted ? "It" : "Est. savings"} leaves out ${which}: no paid request in the logs of the last 7 days matches ${
        uncounted === 1 ? "it" : "them"
      }.`,
    );
  }
  return notes.join(" ");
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
  // A read of its own: on a very large log it can reach the server's time limit,
  // and the other figures stay then.
  const savingsRead = useAnalyticsOverview(
    { start: weekAgo, end: now, gatewayId, cacheSavings: true },
    { meta: { errorHandled: true } },
  );

  // Compute cache hits from hit rate and total requests
  // A week with no requests has no hit rate (a dash, not 0.0%).
  const totalRequests = val(overview?.total_requests);
  const cacheHitRate = perRequest(totalRequests, val(overview?.cache_hit_rate));

  // What the cached answers cost when they were paid for. The server counts a
  // hit without such a request apart, and never guesses it: a floor then.
  const savings =
    overviewFailed || savingsRead.isError
      ? undefined
      : savingsRead.data?.cache_savings;
  let cacheHits = savings?.hits ?? val(overview?.cache_hits);
  if (cacheHits == null && cacheHitRate != null && totalRequests != null) {
    cacheHits = Math.round(
      (Number(cacheHitRate) / 100) * Number(totalRequests),
    );
  } else if (cacheHits == null && totalRequests != null) {
    // No requests: no hits either, a true 0.
    if (Number(totalRequests) === 0) cacheHits = 0;
  }
  let failure = null;
  if (overviewFailed)
    failure = "The cache figures for the last 7 days could not be loaded.";
  else if (savingsRead.isError)
    failure =
      "What the cache saved in the last 7 days could not be worked out.";
  const note = savingsNote(savings);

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
            default TTL, and whether the same words written another way match.
            Backend, max entries, and edge settings are never read for an
            org, so they are not shown. */}
        <Stack spacing={1}>
          <InfoLine label="Enabled" value={cache?.enabled ? "Yes" : "No"} />
          <InfoLine
            label="Default TTL"
            value={cache?.defaultTtl ?? cache?.default_ttl ?? EMPTY}
          />
          <InfoLine
            label={SAME_WORDS_LABEL}
            value={
              cache?.semantic?.enabled === true
                ? `On. ${SAME_WORDS_NEEDS}`
                : cache?.enabled && cache?.semantic?.enabled == null
                  ? "The gateway's own setting"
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
        {failure && (
          <Alert
            severity="warning"
            action={
              <Button
                variant="outlined"
                color="inherit"
                size="small"
                onClick={() => {
                  refetchOverview();
                  savingsRead.refetch();
                }}
              >
                Try again
              </Button>
            }
          >
            {failure}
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
              value: savingsText(savings),
            },
          ]}
        />
        {note && (
          <Typography typography="s2" color="text.secondary">
            {note}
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
