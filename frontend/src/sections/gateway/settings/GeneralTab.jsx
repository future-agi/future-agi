import React, { Suspense, lazy, useEffect, useRef } from "react";
import PropTypes from "prop-types";
import { useLocation, useSearchParams } from "react-router-dom";
import Box from "@mui/material/Box";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";

import { paths } from "src/routes/paths";

import EventTime from "../components/EventTime";
import { PageLink } from "../components/frame";
import { isGatewayControlHidden } from "../shell/page-status";
import {
  CopyButton,
  GatewayHealthChip,
  KeyValueList,
  SettingsPanel,
} from "./ui";
import {
  NOT_REPORTED,
  enforcedSectionsText,
  formatMs,
  isBlock,
  lastHealthCheck,
  notEnforcedSectionsText,
  onOff,
} from "./gatewayReport";
import { GATEWAY_MONO } from "../utils/fonts";
import { gatewayDisplayName } from "../utils/productName";
import { trimBaseUrl } from "../utils/snippetBaseUrl";
import {
  DERIVED_ENDPOINT_NOTE,
  REPORTED_ENDPOINT_NOTE,
  gatewayEndpoint,
} from "../utils/gatewayEndpoint";

// While gateway credits are hidden (shell/page-status.js), the Billing &
// credits panel and the billing hooks behind it are not loaded at all.
const BillingCreditsPanel = isGatewayControlHidden("managedCredits")
  ? null
  : lazy(() => import("./BillingCreditsPanel"));

// Email alerts are managed here: the gateway still sends them
// (agentcc/services/log_ingestion.py), so an existing alert must stay
// listable, switchable and deletable.
const EmailAlertsCard = lazy(() => import("./EmailAlertsCard"));

// The live check's answer only: the provider count and the check time
// already show in the Providers and Last health check rows.
function HealthLine({ health }) {
  if (!health) return null;
  if (health.ok) {
    return (
      <Typography typography="s2" color="text.secondary">
        {`Gateway answered: ${health.result?.status || "healthy"}`}
      </Typography>
    );
  }
  return (
    <Typography typography="s2" color="error.main">
      {health.denied ? "Health check not authorized" : "Gateway did not answer"}
    </Typography>
  );
}

HealthLine.propTypes = { health: PropTypes.object };

// "Oct 21, 03:04 PM (healthy)": the last recorded check, an event time.
function LastHealthCheck({ config, gateway }) {
  const check = lastHealthCheck(config, gateway);
  if (!check) return "No check recorded";
  return (
    <>
      <EventTime value={check.at} fallback={String(check.at)} />
      {check.outcome ? ` (${check.outcome})` : ""}
    </>
  );
}

LastHealthCheck.propTypes = {
  config: PropTypes.object,
  gateway: PropTypes.object,
};

// Beside the Endpoint when it is the placeholder (the Overview's notes,
// without its request).
const ENDPOINT_PLACEHOLDER_NOTE =
  "This is a placeholder. Replace it with your gateway's address before you call it.";
const ENDPOINT_UNAVAILABLE_NOTE =
  "The gateway's public URL isn't available from the console right now, so this is a placeholder. Replace it with your gateway's address, or reload the page to try again.";
// Beside the address the gateway reports, when it is not the Endpoint.
const REPORTED_ADDRESS_NOTE =
  "Not confirmed reachable from outside this network. Applications should call the endpoint above.";

// A web address in code type, with its Copy button when one is given.
function Address({ url, copyLabel }) {
  return (
    <Box sx={{ display: "flex", alignItems: "center", gap: 0.5, minWidth: 0 }}>
      <Box
        component="code"
        sx={{
          fontFamily: GATEWAY_MONO,
          typography: "s1",
          overflowWrap: "anywhere",
        }}
      >
        {url}
      </Box>
      {copyLabel && <CopyButton text={url} label={copyLabel} />}
    </Box>
  );
}

Address.propTypes = {
  url: PropTypes.string.isRequired,
  copyLabel: PropTypes.string,
};

const LOG_STORAGE_SETTING = `${paths.dashboard.gateway.settings}?tab=org-config&section=security&focus=log-storage`;

function NotReported({ what }) {
  return (
    <Typography typography="s1" color="text.secondary">
      {`This gateway did not report its ${what} settings.`}
    </Typography>
  );
}

NotReported.propTypes = { what: PropTypes.string.isRequired };

// General: who the gateway is, whether it answers and what it reports about
// itself, where its billing lives (central Settings > Billing), and email
// alerts. Every server, logging and enforcement value is the gateway's own
// (GET /-/config, passed through by the config read); a value it does not
// report reads "Not reported", never a default.
export default function GeneralTab({
  gateway,
  config,
  health,
  hosted,
  deploymentModeConfirmed = false,
}) {
  // The Overview's Endpoint: the confirmed public address; on a confirmed
  // self-hosted gateway, the address this browser reaches it at (derived from
  // this page's host name and the gateway's published port) or its reported
  // address, each said to be so; else the marked placeholder with the same
  // note (utils/gatewayEndpoint.js).
  const endpoint = gatewayEndpoint(gateway?.baseUrl, {
    hosted,
    deploymentModeConfirmed,
  });
  const endpointConfigured = endpoint.configured;
  // Healthy is said only for a health check on record or run on this page;
  // before one, the gateway list's read says only that it answered.
  const checked = Boolean(health) || Boolean(lastHealthCheck(config, gateway));
  // The address the gateway reports (it can be a loopback or in-cluster
  // address): kept, under its own name, when it is not the Endpoint. Not
  // when the Endpoint was derived in its place: that report is the address
  // inside the install, which a browser here does not reach.
  const reported = trimBaseUrl(gateway?.baseUrl);
  const showReported =
    Boolean(reported) && reported !== endpoint.url && !endpoint.derived;
  const server = isBlock(config?.server) ? config.server : null;
  // The API keeps the block of the node back, and gives this one value of it.
  const longestRequest = config?.gateway?.max_request_timeout_ms;
  const logging = isBlock(config?.logging) ? config.logging : null;
  const costTracking = config?.cost_tracking ?? config?.costTracking ?? {};
  const notEnforced = notEnforcedSectionsText(config);
  const { key: visit } = useLocation();
  const [searchParams] = useSearchParams();
  const linkedToLogging = searchParams.get("section") === "logging";
  const loggingRef = useRef(null);
  useEffect(() => {
    if (!linkedToLogging) return undefined;
    const afterPageScrollReset = requestAnimationFrame(() =>
      loggingRef.current?.scrollIntoView?.({ block: "center" }),
    );
    return () => cancelAnimationFrame(afterPageScrollReset);
  }, [linkedToLogging, visit]);

  return (
    <Stack spacing={2}>
      <SettingsPanel
        title="Gateway info"
        description="The endpoint your applications call, whether it answers, and which organization settings it enforces."
        testId="gateway-identity"
      >
        <KeyValueList
          rows={[
            { label: "Name", value: gatewayDisplayName(gateway?.name) },
            {
              label: "Endpoint",
              value: !reported ? (
                "Gateway URL not configured"
              ) : (
                <Stack spacing={0.5} sx={{ minWidth: 0 }}>
                  <Address
                    url={endpoint.url}
                    copyLabel={endpointConfigured ? "Copy endpoint" : undefined}
                  />
                  {endpoint.asReported && (
                    <Typography typography="s2" color="text.secondary">
                      {REPORTED_ENDPOINT_NOTE}
                    </Typography>
                  )}
                  {endpoint.derived && (
                    <Typography typography="s2" color="text.secondary">
                      {DERIVED_ENDPOINT_NOTE}
                    </Typography>
                  )}
                  {!endpointConfigured && (
                    <Typography typography="s2" color="text.secondary">
                      {endpoint.kind === "placeholder"
                        ? ENDPOINT_PLACEHOLDER_NOTE
                        : ENDPOINT_UNAVAILABLE_NOTE}
                    </Typography>
                  )}
                </Stack>
              ),
            },
            {
              label: "Address the gateway reports",
              hidden: !showReported,
              value: (
                <Stack spacing={0.5} sx={{ minWidth: 0 }}>
                  <Address url={reported} copyLabel="Copy reported address" />
                  <Typography typography="s2" color="text.secondary">
                    {REPORTED_ADDRESS_NOTE}
                  </Typography>
                </Stack>
              ),
            },
            {
              label: "Status",
              value: (
                <Stack spacing={0.5} alignItems="flex-start">
                  <GatewayHealthChip
                    status={gateway?.status}
                    checked={checked}
                  />
                  <HealthLine health={health} />
                </Stack>
              ),
            },
            {
              label: "Providers",
              value: String(gateway?.providerCount ?? "—"),
            },
            { label: "Models", value: String(gateway?.modelCount ?? "—") },
            {
              label: "Last health check",
              value: <LastHealthCheck config={config} gateway={gateway} />,
            },
            {
              label: "Org sections enforced",
              value: enforcedSectionsText(config),
            },
            {
              label: "Org sections not enforced",
              value: notEnforced,
              hidden: !notEnforced,
            },
          ]}
        />
      </SettingsPanel>

      <SettingsPanel
        title="Server configuration"
        description="The timeouts this gateway node runs with."
        testId="gateway-server"
      >
        {server ? (
          <KeyValueList
            rows={[
              {
                label: "Host",
                value:
                  typeof server.host === "string"
                    ? server.host || "All interfaces"
                    : NOT_REPORTED,
              },
              { label: "Port", value: String(server.port ?? NOT_REPORTED) },
              {
                label: "Read timeout",
                value: formatMs(server.read_timeout_ms),
              },
              {
                label: "Write timeout",
                value: formatMs(server.write_timeout_ms),
              },
              {
                label: "Idle timeout",
                value: formatMs(server.idle_timeout_ms),
              },
              {
                label: "Max request time",
                value: formatMs(server.max_request_timeout_ms),
              },
            ]}
          />
        ) : longestRequest != null ? (
          <KeyValueList
            rows={[
              { label: "Max request time", value: formatMs(longestRequest) },
            ]}
          />
        ) : (
          <NotReported what="server" />
        )}
      </SettingsPanel>

      <Box ref={loggingRef}>
        <SettingsPanel
          title="Logging"
          description="What this gateway node writes to its request log."
          testId="gateway-logging"
          actions={
            <PageLink to={LOG_STORAGE_SETTING}>Log storage settings</PageLink>
          }
        >
          {logging ? (
            <KeyValueList
              rows={[
                { label: "Level", value: logging.level || NOT_REPORTED },
                {
                  label: "Request logging",
                  value: onOff(logging.request_logging, "Enabled", "Disabled"),
                },
                {
                  label: "Include bodies",
                  value: onOff(logging.include_bodies, "Yes", "No"),
                },
                {
                  label: "Content mode",
                  value: logging.content_mode || NOT_REPORTED,
                },
              ]}
            />
          ) : (
            <NotReported what="logging" />
          )}
        </SettingsPanel>
      </Box>

      <SettingsPanel
        title="Cost tracking"
        description="Whether this gateway prices the requests it serves."
        testId="gateway-cost-tracking"
      >
        <KeyValueList
          rows={[
            { label: "Enabled", value: costTracking.enabled ? "Yes" : "No" },
          ]}
        />
      </SettingsPanel>

      {BillingCreditsPanel && (
        <Suspense fallback={null}>
          <BillingCreditsPanel />
        </Suspense>
      )}

      <Suspense fallback={null}>
        <EmailAlertsCard />
      </Suspense>
    </Stack>
  );
}

GeneralTab.propTypes = {
  gateway: PropTypes.object,
  // From GatewayContext: whether this is Future AGI Cloud, and whether the
  // deployment mode was confirmed (they decide what the Endpoint shows).
  hosted: PropTypes.bool,
  deploymentModeConfirmed: PropTypes.bool,
  // The gateway config read (useGatewayConfig): its server, logging and
  // org_sections_* blocks are the gateway's own.
  config: PropTypes.object,
  health: PropTypes.shape({
    ok: PropTypes.bool,
    denied: PropTypes.bool,
    at: PropTypes.instanceOf(Date),
    result: PropTypes.object,
  }),
};
