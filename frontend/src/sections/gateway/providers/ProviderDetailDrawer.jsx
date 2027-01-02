import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Chip from "@mui/material/Chip";
import Divider from "@mui/material/Divider";
import Link from "@mui/material/Link";
import Typography from "@mui/material/Typography";

import { paths } from "src/routes/paths";
import { fDateTime } from "src/utils/format-time";
import { RouterLink } from "src/routes/components";

import {
  GatewayDetailDrawer,
  GatewayStatusChip,
  PageLink,
} from "../components/frame";
import GatewayAdminOnly from "../components/GatewayAdminOnly";
import { modelPath } from "../models/modelLinks";
import { orgModelPageId } from "../models/orgServed";
import { DetailFigure, DetailRow, DetailSection } from "./ui/DetailRows";
import FaIcon from "./ui/FaIcon";
import CopyReferenceButton from "../mcp/components/CopyReferenceButton";
import { apiFormatLabel } from "./utils";
import { maskedKey } from "./maskedKey";
import { droppedModelCount } from "./modelIdSafety";
import {
  formatProviderTestError,
  formatProviderTestResult,
  useTestProviderCredential,
} from "./hooks/useTestProviderCredential";
import {
  formatCount,
  formatErrorRate,
  formatLatency,
  formatSeconds,
  PROVIDER_STATUS,
} from "./provider-rows";

// Saved model IDs the gateway config read held back (it never names them):
// they stay saved but are not offered to requests until the credential is
// replaced.
function heldBackSentence(count) {
  return count === 1
    ? "1 saved model is held back and isn't offered to requests. Replace this provider's credential to offer it again."
    : `${count} saved models are held back and aren't offered to requests. Replace this provider's credential to offer them again.`;
}

// "Added by Admin at 29 Nov 2026 10:15 AM": a role, never a person's name. A
// key saved before hints existed has no role on record; only Owners and Admins
// could save one.
function addedByLine(hint) {
  const role = hint.added_by_role || "an Owner or Admin";
  const at = fDateTime(hint.added_at);
  return at ? `Added by ${role} at ${at}` : `Added by ${role}`;
}

// One provider: its status and last 24 hours from the org's own request
// logs, how the gateway reaches it, and the models it serves. The stored key
// is never sent back to the browser, so it is described, not shown; an Owner
// or Admin also sees its hint (the last four characters, kept at save time,
// shown masked) and who added it. Edit and
// Remove are Owner or Admin only; for anyone else they show disabled and say
// why. Each model opens its model page (Overview, Try it, API) where
// `orgProviders`, the providers list the model page reads, has this provider
// serve it; any other model is shown without a link.
export default function ProviderDetailDrawer({
  row,
  onClose,
  canWrite,
  onEdit,
  onRemove,
  orgProviders,
}) {
  const open = Boolean(row);
  const heldBack = droppedModelCount(row?.config?.dropped_model_count);
  const status = PROVIDER_STATUS[row?.status] || PROVIDER_STATUS.unknown;
  // Owner or Admin only (the read leaves the field out for anyone else).
  const keyHint = canWrite ? row?.config?.key_hint : null;
  const credentialId = canWrite ? row?.config?.id : null;
  const { mutateAsync: testCredential } = useTestProviderCredential();
  // { pending, result, error } for the last test run on this credential.
  const [test, setTest] = useState({});
  const runTest = async (id) => {
    setTest({ pending: true, id });
    try {
      const result = await testCredential(id);
      setTest({ id, result });
    } catch (err) {
      setTest({ id, error: err });
    }
  };
  // A result belongs to the provider it was run for.
  const shown = test.id === credentialId ? test : {};
  // Analytics reads no provider parameter, so the link opens it as it is
  // (group by provider there) and claims no filter.
  const analyticsHref = paths.dashboard.gateway.analytics;
  const providerId = row?.id;
  const requestLinks = useMemo(() => {
    if (!providerId) return null;
    const end = new Date();
    const params = new URLSearchParams({
      provider: providerId,
      started_after: new Date(
        end.getTime() - 24 * 60 * 60 * 1000,
      ).toISOString(),
      started_before: end.toISOString(),
    });
    const all = `${paths.dashboard.gateway.logs}?${params}`;
    params.set("is_error", "true");
    return { all, errors: `${paths.dashboard.gateway.logs}?${params}` };
  }, [providerId]);

  return (
    <GatewayDetailDrawer
      open={open}
      onClose={onClose}
      title={row?.displayName || ""}
      subtitle={row ? "Your own key" : undefined}
      actions={
        row ? (
          <Box sx={{ display: "flex", gap: 1, flexWrap: "wrap" }}>
            <GatewayAdminOnly allowed={Boolean(canWrite)}>
              <Button
                variant="outlined"
                startIcon={<FaIcon name="edit" />}
                onClick={() => onEdit(row)}
                disabled={!canWrite}
              >
                Edit
              </Button>
            </GatewayAdminOnly>
            <GatewayAdminOnly allowed={Boolean(canWrite)}>
              <Button
                variant="outlined"
                color="inherit"
                startIcon={<FaIcon name="delete" />}
                onClick={() => onRemove(row)}
                disabled={!canWrite}
              >
                Remove
              </Button>
            </GatewayAdminOnly>
            {credentialId && (
              <Button
                variant="outlined"
                onClick={() => runTest(credentialId)}
                disabled={shown.pending}
              >
                {shown.pending ? "Testing…" : "Test connection"}
              </Button>
            )}
            <CopyReferenceButton value={row.name} />
          </Box>
        ) : null
      }
    >
      {row && (
        <Box sx={{ display: "flex", flexDirection: "column", gap: 2.5 }}>
          {shown.result && (
            <Alert
              severity={
                shown.result?.outcome === "connected" ? "success" : "warning"
              }
            >
              {formatProviderTestResult(shown.result)}
            </Alert>
          )}
          {shown.error && (
            <Alert severity="error">
              {formatProviderTestError(shown.error)}
            </Alert>
          )}
          <DetailSection
            title="Last 24 hours"
            action={
              <PageLink to={analyticsHref} typography="s2">
                Open Analytics
              </PageLink>
            }
          >
            <Box
              sx={{
                display: "grid",
                gridTemplateColumns: "repeat(3, minmax(0, 1fr))",
                gap: 2,
              }}
            >
              <DetailFigure
                label="Requests"
                value={formatCount(row.requests)}
              />
              <DetailFigure
                label="Avg latency"
                value={formatLatency(row.avgLatencyMs)}
              />
              <DetailFigure
                label="Error rate"
                value={formatErrorRate(row.errorRate)}
              />
            </Box>
            <DetailRow label="Status">
              <Box
                component="span"
                sx={{
                  display: "inline-flex",
                  flexDirection: "column",
                  alignItems: "flex-start",
                  gap: 0.5,
                }}
              >
                <GatewayStatusChip tone={status.tone} label={status.label} />
                {row.statusReason && (
                  <Typography typography="s2" color="text.secondary">
                    {row.statusReason}
                  </Typography>
                )}
              </Box>
            </DetailRow>
            <Typography typography="s2" color="text.secondary">
              From your own requests through the gateway.
            </Typography>
            {requestLinks && (
              <Box sx={{ display: "flex", flexWrap: "wrap", gap: 2 }}>
                <Link
                  color="text.link"
                  component={RouterLink}
                  href={requestLinks.all}
                  onClick={onClose}
                  underline="hover"
                  typography="s2"
                >
                  View provider requests
                </Link>
                <Link
                  color="text.link"
                  component={RouterLink}
                  href={requestLinks.errors}
                  onClick={onClose}
                  underline="hover"
                  typography="s2"
                >
                  View failed requests
                </Link>
              </Box>
            )}
          </DetailSection>

          <Divider />

          <DetailSection title="Connection">
            <Box>
              <DetailRow label="Base URL" mono>
                {row.baseUrl || "—"}
              </DetailRow>
              <DetailRow label="API format">
                {apiFormatLabel(row.apiFormat) || "—"}
              </DetailRow>
              {row.apiFormat === "openai" && row.apiPathPrefix !== null && (
                <DetailRow label="Path prefix" mono>
                  {row.apiPathPrefix === "" ? "None" : row.apiPathPrefix}
                </DetailRow>
              )}
              <DetailRow label="API key">
                Stored encrypted. Never shown again.
              </DetailRow>
              {maskedKey(keyHint) && (
                <DetailRow label="Key hint" mono>
                  {maskedKey(keyHint)}
                </DetailRow>
              )}
              {keyHint && (
                <DetailRow label="Key added">{addedByLine(keyHint)}</DetailRow>
              )}
              <DetailRow label="Timeout">
                {formatSeconds(row.timeout)}
              </DetailRow>
              <DetailRow label="Max concurrent">
                {row.maxConcurrent ?? "—"}
              </DetailRow>
              <DetailRow label="Connection pool">
                {row.connPoolSize ?? "—"}
              </DetailRow>
              {row.passUnknownOptions && (
                <DetailRow label="Picture and sound options">
                  All are sent
                </DetailRow>
              )}
            </Box>
          </DetailSection>

          <Divider />

          <DetailSection title={`Models (${row.models.length})`}>
            {row.models.length > 0 ? (
              <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.5 }}>
                {row.models.map((model) => {
                  const pageId = orgModelPageId(orgProviders, row.id, model);
                  const href = pageId ? modelPath(pageId) : null;
                  return href ? (
                    <Chip
                      key={model}
                      label={model}
                      size="small"
                      variant="outlined"
                      clickable
                      component={RouterLink}
                      href={href}
                    />
                  ) : (
                    <Chip
                      key={model}
                      label={model}
                      size="small"
                      variant="outlined"
                    />
                  );
                })}
              </Box>
            ) : (
              !heldBack && (
                <Typography typography="s1" color="text.secondary">
                  No models selected. Edit the provider to choose some.
                </Typography>
              )
            )}
            {heldBack > 0 && (
              <Typography
                typography="s1"
                color="text.secondary"
                sx={{ mt: row.models.length > 0 ? 1 : 0 }}
              >
                {heldBackSentence(heldBack)}
              </Typography>
            )}
          </DetailSection>
        </Box>
      )}
    </GatewayDetailDrawer>
  );
}

ProviderDetailDrawer.propTypes = {
  row: PropTypes.object,
  onClose: PropTypes.func.isRequired,
  canWrite: PropTypes.bool,
  onEdit: PropTypes.func.isRequired,
  onRemove: PropTypes.func.isRequired,
  // GET /agentcc/gateways/<id>/providers/ providers: which models link.
  orgProviders: PropTypes.array,
};
