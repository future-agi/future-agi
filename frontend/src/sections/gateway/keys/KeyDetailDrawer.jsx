import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Chip,
  Divider,
  Skeleton,
  Stack,
  Typography,
} from "@mui/material";
import Chart from "react-apexcharts";
import { useTheme } from "@mui/material/styles";

import { paths } from "src/routes/paths";

import {
  GatewayDetailDrawer,
  GatewayStatusChip,
  PageLink,
} from "../components/frame";
import GatewayAdminOnly from "../components/GatewayAdminOnly";
import WhyDisabled from "../components/WhyDisabled";
import { useGatewayAdmin } from "../hooks/useGatewayAdmin";
import { useApiKeyDetail } from "./hooks/useApiKeys";
import KeyLiveLimitsSection from "./KeyLiveLimitsSection";
import SecretRotationSection from "./SecretRotationSection";
import { canRotateSecret, rotateSecretRefusal } from "./secretRotation";
import MetricStrip from "src/components/metric-strip";
import CodeBlock from "src/components/code-block";
import { useAnalyticsOverview } from "../analytics/hooks/useAnalyticsOverview";
import { useAnalyticsUsage } from "../analytics/hooks/useAnalyticsUsage";
import { rangeWindow } from "../analytics/analyticsRange";
import EventTime from "../components/EventTime";
import CostTotal from "../components/CostTotal";
import { overviewCost, perRequest, val } from "../utils/analyticsHelpers";
import { formatPercent } from "../utils/formatters";
import { isolatedPointMarkers } from "../utils/chartMarkers";
import { DetailRow, DetailSection } from "../providers/ui/DetailRows";
import FaIcon from "../providers/ui/FaIcon";
import { copyText } from "../models/copyText";
import { API_KEY_ENV } from "../overview/quickstart";
import { PLACEHOLDER_BASE_URL, trimBaseUrl } from "../utils/snippetBaseUrl";
import { RESERVED_KEY_METADATA, canRotate } from "./rotate";
import {
  KEY_STATUS,
  effectiveKeyStatus,
  keyDisplayName,
  keyOwnerName,
  keyPrefixLabel,
  sentenceCase,
} from "./key-format";
import { useKeyRevocation } from "./useKeyRevocation";
import { localTimeTooltip } from "../utils/timeZone";
import { formatFreshness } from "../utils/eventTime";
import {
  policiesForKey,
  useGuardrailPolicies,
} from "../guardrails/hooks/useGuardrailPolicies";
import {
  DORMANT_POLICY_LABEL,
  isDormantPolicy,
} from "../guardrails/policyStatus";

// The key settings the console knows by name; any other plain setting reads
// as sentence-case words. Identity and authority names (id, team, owner,
// access groups, ...) and the organisation are never printed.
const METADATA_LABELS = {
  log_content: "Log content",
  rate_limit_rpm: "Rate limit (requests per minute)",
  rate_limit_tpm: "Rate limit (tokens per minute)",
};
const LOG_CONTENT_WORDS = { metadata_only: "Metadata only" };

// The limits that the gateway holds the key to are named beside them. A key made
// before it did has the numbers alone, and nothing limits it.
const LIMITS = ["rate_limit_rpm", "rate_limit_tpm"];
const HELD_LIMITS = "rate_limits_enforced";
const isHeld = (metadata, name) =>
  String(metadata[HELD_LIMITS] || "")
    .split(",")
    .includes(name);
const limitWords = (metadata, name) => {
  if (!isHeld(metadata, name)) return `${metadata[name]} (not enforced)`;
  return String(metadata[name]) === "0" ? "None" : String(metadata[name]);
};

// Raw ids are never content (A6): a setting named "..._id", or whose value is
// a uuid, a long hex string or a prefixed id, is not printed.
const ID_VALUE =
  /^(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{20,}|(?:key|gw|org|usr|user|team|sk|fa)[_-][A-Za-z0-9_-]{8,})$/i;
const isIdLike = (name, value) =>
  /(^|[_-])ids?$/i.test(name) || ID_VALUE.test(String(value));

function metadataRowsFor(metadata) {
  if (!metadata || typeof metadata !== "object") return [];
  const rows = Object.entries(metadata)
    .filter(
      ([name, value]) =>
        name !== "org_id" &&
        // Shown as Allowed IP addresses, from the list the gateway applies.
        name !== "allowed_ips" &&
        name !== HELD_LIMITS &&
        !RESERVED_KEY_METADATA.has(name) &&
        value !== null &&
        value !== undefined &&
        value !== "" &&
        typeof value !== "object" &&
        !isIdLike(name, value),
    )
    .map(([name, value]) => {
      let words = String(value);
      if (name === "log_content")
        words = LOG_CONTENT_WORDS[value] || sentenceCase(value);
      else if (LIMITS.includes(name)) words = limitWords(metadata, name);
      return {
        name,
        label: METADATA_LABELS[name] || sentenceCase(name),
        value: words,
      };
    });
  // Two settings that read the same keep their own name to tell them apart.
  const count = {};
  rows.forEach((row) => {
    count[row.label] = (count[row.label] || 0) + 1;
  });
  return rows.map((row) => [
    count[row.label] > 1 ? `${row.label} (${row.name})` : row.label,
    row.value,
  ]);
}

function ChipList({ items, emptyText }) {
  if (!items?.length) {
    return (
      <Typography typography="s1" color="text.secondary">
        {emptyText}
      </Typography>
    );
  }
  return (
    <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.5 }}>
      {items.map((item) => (
        <Chip key={item} label={item} size="small" variant="outlined" />
      ))}
    </Box>
  );
}

ChipList.propTypes = {
  items: PropTypes.arrayOf(PropTypes.string),
  emptyText: PropTypes.string.isRequired,
};

// The Usage panel's range, from the Analytics range table: the table also
// gives its bucket size, so the panel asks for the same buckets as Analytics.
const KEY_USAGE_RANGE = "7d";

// One API key: its details and access, its last 7 days of use from the
// request logs, and (on a live key) Edit, Rotate and Revoke, which the page
// carries out. Rotate also requires ownership; an active member may revoke their
// own key, identified by the server's user ID rather than its contact label.
const KeyDetailDrawer = ({
  keyId,
  open,
  onClose,
  gatewayId,
  requestBaseUrl,
  onEdit,
  onRotate,
  onRotateSecret,
  onRevoke,
  revokeWarning,
  paperRef,
}) => {
  const theme = useTheme();
  const { canEdit: canWrite } = useGatewayAdmin();
  const { canRevoke, userId } = useKeyRevocation();
  const { data, isLoading, isError, error, refetch, isFetching } =
    useApiKeyDetail(open ? keyId : null);
  const readFailed = isError || Boolean(error);
  const notFound =
    Number(error?.response?.status ?? error?.statusCode ?? error?.status) ===
    404;
  // A cached row does not turn a failed detail refetch into an authoritative
  // record. Keep the same key selected for Retry, with no stale write actions.
  const keyData = readFailed ? null : data;

  // Per-key analytics: last 7 days, once the key (and its gateway id) is known.
  const resolvedKeyId = keyData?.gatewayKeyId;
  // Refresh moves the window's end up to now, so a call made since the drawer
  // opened is counted.
  const [usageWindow, setUsageWindow] = useState(() =>
    rangeWindow(KEY_USAGE_RANGE),
  );

  const analyticsParams = useMemo(
    () => ({
      start: usageWindow.start,
      end: usageWindow.end,
      gatewayId,
      apiKeyId: resolvedKeyId,
    }),
    [usageWindow, gatewayId, resolvedKeyId],
  );

  // These are ambient reads of this drawer's Usage panel, not the result of
  // anything the user just submitted. `errorHandled` keeps the app-wide query
  // error toast off them, so a failed refetch cannot land next to a save and
  // read as "your save failed"; the panel reports it where it happened.
  const analyticsOptions = {
    enabled: open && Boolean(resolvedKeyId),
    // Shared analytics retains the previous filter's data; this entity drawer
    // must never relabel the previous key's figures as the newly selected key.
    placeholderData: undefined,
    meta: { errorHandled: true },
  };

  const overviewQuery = useAnalyticsOverview(
    resolvedKeyId ? analyticsParams : {},
    analyticsOptions,
  );

  const usageQuery = useAnalyticsUsage(
    resolvedKeyId
      ? { ...analyticsParams, granularity: usageWindow.granularity }
      : {},
    analyticsOptions,
  );

  const { data: overviewData, isError: overviewFailed } = overviewQuery;
  const { isError: usageFailed } = usageQuery;
  const overviewPending =
    overviewQuery.isLoading ||
    overviewQuery.isPending ||
    overviewQuery.isPlaceholderData ||
    !overviewData;
  const usagePending =
    usageQuery.isLoading ||
    usageQuery.isPending ||
    usageQuery.isPlaceholderData ||
    !usageQuery.data;
  const usageData =
    resolvedKeyId && !usageFailed && !usagePending ? usageQuery.data : null;
  const usageFetching = overviewQuery.isFetching || usageQuery.isFetching;
  const analyticsFailed = overviewFailed || usageFailed;
  // Unknown and pending reads are not successful zero-traffic measurements.
  const figure = (read) => {
    if (!resolvedKeyId || overviewFailed) return "\u2014";
    return overviewPending ? (
      <Skeleton width={56} role="status" aria-label="Loading…" />
    ) : (
      read()
    );
  };

  const sparklineSeries = useMemo(() => {
    const series = usageData?.series;
    if (!series?.length) return [];
    return [
      {
        name: "Requests",
        data: series.map((p) => ({
          x: new Date(p.bucket).getTime(),
          y: p.request_count ?? 0,
        })),
      },
    ];
  }, [usageData]);

  const sparklineOptions = useMemo(
    () => ({
      chart: {
        type: "area",
        sparkline: { enabled: true },
        toolbar: { show: false },
      },
      colors: [theme.palette.primary.main],
      markers: isolatedPointMarkers(
        sparklineSeries,
        [theme.palette.primary.main],
        theme.palette.background.paper,
      ),
      stroke: { curve: "smooth", width: 2 },
      fill: { type: "solid", opacity: 0.15 },
      tooltip: {
        theme: theme.palette.mode,
        x: localTimeTooltip(),
        y: { formatter: (v) => (v != null ? v.toLocaleString() : "0") },
      },
    }),
    [theme, sparklineSeries],
  );

  const { data: guardrailPolicies } = useGuardrailPolicies();
  const keyPolicies = useMemo(
    () => (keyData ? policiesForKey(guardrailPolicies, keyData.id) : []),
    [guardrailPolicies, keyData],
  );
  const effectiveStatus = keyData ? effectiveKeyStatus(keyData) : null;
  const revokedLocally =
    effectiveStatus === "revoked" || Boolean(revokeWarning);
  const status =
    KEY_STATUS[revokedLocally ? "revoked" : effectiveStatus] || null;
  const live = effectiveStatus === "active" && !revokedLocally;
  const revocable =
    ["active", "pending", "failed"].includes(effectiveStatus) &&
    !revokedLocally;
  const metadataRows = metadataRowsFor(keyData?.metadata);
  // Secret rotation (TH-14033): who may revoke the key may end its grace
  // period and, unless it belongs to another person, rotate its secret.
  const rotatable = live && canRotateSecret(keyData, canRevoke, userId);
  const logsHref = `${paths.dashboard.gateway.logs}?api_key_id=${encodeURIComponent(
    keyData?.gatewayKeyId || keyId || "",
  )}`;

  return (
    <GatewayDetailDrawer
      open={open}
      paperRef={paperRef}
      onClose={onClose}
      title={
        keyData
          ? keyDisplayName(keyData)
          : isLoading
            ? "Loading key"
            : "API key"
      }
      subtitle={keyData ? keyPrefixLabel(keyData.keyPrefix) : undefined}
      actions={
        keyData && revocable ? (
          <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap" }}>
            {live && (
              <GatewayAdminOnly allowed={canWrite}>
                <Button
                  variant="outlined"
                  startIcon={<FaIcon name="edit" />}
                  onClick={() => onEdit?.(keyData)}
                  disabled={!canWrite}
                >
                  Edit
                </Button>
              </GatewayAdminOnly>
            )}
            {canRotate(keyData, userId) && canRevoke(keyData) && (
              <GatewayAdminOnly allowed={canWrite}>
                <Button
                  variant="outlined"
                  startIcon={<FaIcon name="reload" />}
                  onClick={() => canWrite && onRotate?.(keyData)}
                  disabled={!canWrite}
                >
                  Rotate key
                </Button>
              </GatewayAdminOnly>
            )}
            {live && canRevoke(keyData) && (
              <WhyDisabled reason={rotateSecretRefusal(keyData, userId)}>
                <Button
                  variant="outlined"
                  onClick={() => rotatable && onRotateSecret?.(keyData)}
                  disabled={!rotatable}
                >
                  Rotate secret
                </Button>
              </WhyDisabled>
            )}
            <GatewayAdminOnly allowed={canRevoke(keyData)}>
              <Button
                variant="outlined"
                onClick={() => canRevoke(keyData) && onRevoke?.(keyData)}
                disabled={!canRevoke(keyData)}
              >
                Revoke
              </Button>
            </GatewayAdminOnly>
          </Box>
        ) : null
      }
    >
      {isLoading ? (
        <Stack spacing={2}>
          <Skeleton width="60%" height={28} />
          <Skeleton width="40%" />
          <Skeleton variant="rounded" height={160} />
        </Stack>
      ) : readFailed && !notFound ? (
        <Alert
          severity="error"
          action={
            <Button
              variant="outlined"
              color="inherit"
              disabled={isFetching}
              onClick={() => refetch()}
            >
              {isFetching ? "Trying again…" : "Try again"}
            </Button>
          }
        >
          <Typography typography="s1">Could not load this key</Typography>
          <Typography typography="s2">
            Try again to load its details.
          </Typography>
        </Alert>
      ) : keyData ? (
        <Stack spacing={2.5}>
          {revokedLocally && (
            <Alert severity="warning">
              {revokeWarning && (
                <Typography sx={{ mb: 1 }}>{revokeWarning}</Typography>
              )}
              Gateway enforcement is not confirmed by this local status.
              Requests may still be accepted until the gateway applies the
              revocation.
            </Alert>
          )}
          <DetailSection
            title="Details"
            action={
              keyData.gatewayKeyId ? (
                <Button
                  variant="outlined"
                  size="small"
                  startIcon={<FaIcon name="copy" />}
                  onClick={() =>
                    copyText(keyData.gatewayKeyId, "Reference copied")
                  }
                >
                  Copy reference
                </Button>
              ) : null
            }
          >
            <Box>
              <DetailRow label="Status">
                {status ? (
                  <GatewayStatusChip tone={status.tone} label={status.label} />
                ) : keyData.status ? (
                  <GatewayStatusChip
                    tone="neutral"
                    label={sentenceCase(keyData.status)}
                  />
                ) : (
                  "—"
                )}
              </DetailRow>
              <DetailRow label="Key" mono>
                {keyPrefixLabel(keyData.keyPrefix)}
              </DetailRow>
              <DetailRow label="Owner">
                {keyOwnerName(keyData) || "—"}
              </DetailRow>
              <DetailRow label="Created">
                <EventTime value={keyData.created_at} fallback="—" />
              </DetailRow>
              <DetailRow label="Updated">
                <EventTime value={keyData.updated_at} fallback="—" />
              </DetailRow>
              <DetailRow label="Last used">
                <EventTime value={keyData.last_used_at} fallback="Never" />
              </DetailRow>
              <DetailRow label="Expires">
                <EventTime value={keyData.expires_at} fallback="Never" />
              </DetailRow>
            </Box>
          </DetailSection>

          {keyData.secretRotatedAt && (
            <SecretRotationSection
              keyData={keyData}
              live={live}
              canEndGrace={canRevoke(keyData)}
              onChanged={refetch}
            />
          )}

          <Divider />

          <DetailSection title="Allowed models">
            <ChipList items={keyData.allowedModels} emptyText="All models" />
          </DetailSection>
          <DetailSection title="Allowed providers">
            <ChipList
              items={keyData.allowedProviders}
              emptyText="All providers"
            />
          </DetailSection>
          {keyData.allowedIps && (
            <DetailSection title="Allowed IP addresses">
              <ChipList items={keyData.allowedIps} emptyText="Any address" />
            </DetailSection>
          )}

          {metadataRows.length > 0 && (
            <DetailSection title="Settings">
              <Box>
                {metadataRows.map(([label, value]) => (
                  <DetailRow key={label} label={label}>
                    {value}
                  </DetailRow>
                ))}
              </Box>
            </DetailSection>
          )}

          {live && (
            <KeyLiveLimitsSection gatewayId={gatewayId} keyId={keyData.id} />
          )}

          <Divider />

          <DetailSection
            title="Usage (last 7 days)"
            action={
              <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
                <Button
                  variant="outlined"
                  size="small"
                  startIcon={<FaIcon name="reload" />}
                  disabled={!resolvedKeyId || usageFetching}
                  onClick={() => setUsageWindow(rangeWindow(KEY_USAGE_RANGE))}
                >
                  Refresh
                </Button>
                <PageLink to={logsHref} typography="s2" onClick={onClose}>
                  View logs
                </PageLink>
              </Box>
            }
          >
            {analyticsFailed && (
              <Alert
                severity="error"
                action={
                  <Button
                    variant="outlined"
                    color="inherit"
                    size="small"
                    disabled={usageFetching}
                    onClick={() => {
                      if (overviewFailed) overviewQuery.refetch?.();
                      if (usageFailed) usageQuery.refetch?.();
                    }}
                  >
                    Try again
                  </Button>
                }
              >
                Usage for this key could not be loaded.
              </Alert>
            )}
            <MetricStrip
              wrap
              items={[
                {
                  key: "requests",
                  label: "Requests",
                  value: figure(() =>
                    Number(
                      val(overviewData?.total_requests) ?? 0,
                    ).toLocaleString(),
                  ),
                },
                {
                  key: "cost",
                  label: "Cost",
                  value: figure(() => (
                    <CostTotal {...overviewCost(overviewData)} />
                  )),
                },
                {
                  key: "tokens",
                  label: "Tokens",
                  value: figure(() =>
                    Number(
                      val(overviewData?.total_tokens) ?? 0,
                    ).toLocaleString(),
                  ),
                },
                {
                  key: "error-rate",
                  label: "Error rate",
                  value: figure(() =>
                    formatPercent(
                      perRequest(
                        overviewData?.total_requests,
                        val(overviewData?.error_rate),
                      ),
                    ),
                  ),
                },
              ]}
            />
            {resolvedKeyId && !overviewPending && !overviewFailed && (
              <Typography typography="s2" color="text.secondary">
                {formatFreshness(overviewQuery.dataUpdatedAt)}
              </Typography>
            )}
            {resolvedKeyId && !usageFailed && usagePending && (
              <Skeleton
                variant="rounded"
                height={100}
                role="status"
                aria-label="Loading request history…"
              />
            )}
            {sparklineSeries.length > 0 && (
              <Chart
                type="area"
                height={100}
                options={sparklineOptions}
                series={sparklineSeries}
              />
            )}
          </DetailSection>

          {keyPolicies.length > 0 && (
            <>
              <Divider />
              <DetailSection title="Guardrail policies">
                <Stack spacing={1}>
                  {keyPolicies.map((policy) => (
                    <Stack
                      key={policy.id}
                      direction="row"
                      alignItems="center"
                      spacing={1}
                      flexWrap="wrap"
                    >
                      <PageLink
                        to={`${paths.dashboard.gateway.guardrails.policies}?policy=${policy.id}`}
                        onClick={onClose}
                      >
                        {policy.name}
                      </PageLink>
                      <Chip
                        size="small"
                        variant="outlined"
                        color={policy.mode === "monitor" ? "info" : "warning"}
                        label={
                          policy.mode === "monitor" ? "Monitor" : "Enforce"
                        }
                      />
                      {isDormantPolicy(policy) && (
                        <Chip
                          size="small"
                          variant="outlined"
                          color="warning"
                          label={DORMANT_POLICY_LABEL}
                          data-testid={`key-policy-dormant-${policy.id}`}
                        />
                      )}
                    </Stack>
                  ))}
                </Stack>
              </DetailSection>
            </>
          )}

          <Divider />

          <DetailSection title="Key self-check (GET /v1/key)">
            <Typography typography="s3" color="text.secondary" sx={{ mb: 1 }}>
              Call GET /v1/key with this virtual key to inspect live spend,
              budget limits, expiry, and allowed models or providers.
            </Typography>
            {(() => {
              const originUrl = (
                trimBaseUrl(requestBaseUrl) || PLACEHOLDER_BASE_URL
              ).replace(/\/v1\/?$/, "");
              const selfCheckUrl = `${originUrl}/v1/key`;
              return (
                <CodeBlock
                  code={`curl -s "${selfCheckUrl}" \\\n  -H "Authorization: Bearer $${API_KEY_ENV}"`}
                  copyText={`curl -s "${selfCheckUrl}" -H "Authorization: Bearer $${API_KEY_ENV}"`}
                  ariaLabel="Copy self-check command"
                />
              );
            })()}
          </DetailSection>
        </Stack>
      ) : (
        <Typography typography="s1" color="text.secondary">
          This key was not found. It may have been deleted.
        </Typography>
      )}
    </GatewayDetailDrawer>
  );
};

KeyDetailDrawer.propTypes = {
  keyId: PropTypes.string,
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  gatewayId: PropTypes.string,
  requestBaseUrl: PropTypes.string,
  onEdit: PropTypes.func,
  onRotate: PropTypes.func,
  onRotateSecret: PropTypes.func,
  onRevoke: PropTypes.func,
  revokeWarning: PropTypes.string,
  paperRef: PropTypes.oneOfType([PropTypes.func, PropTypes.object]),
};

export default KeyDetailDrawer;
