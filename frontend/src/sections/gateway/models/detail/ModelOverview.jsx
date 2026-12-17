import React, { useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Chip, Link, Tab, Tooltip, Typography } from "@mui/material";
import { CustomTabs } from "src/components/tabs/tabs";
import { alpha } from "@mui/material/styles";

import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";

import {
  CAPABILITIES,
  formatPerMillion,
  formatTokenCount,
} from "../catalog";
import { ACCESS, plainDescription } from "../catalogRows";
import { MANAGED_MODE_LABEL, OWN_KEY_LABEL } from "../../utils/providerLabel";
import ModelHealth from "./ModelHealth";
import { pricingColumns } from "./pricingColumns";
import { modelRoutes, perRequestPrices, pricingRows } from "./modelFacts";
import { CopyButton, FACT_CELL, FactGrid, FactText, Mono, Section } from "./Section";
import { GATEWAY_MONO } from "../../utils/fonts";
import { hasInclusivePrice } from "../inclusivePricing";
import { InclusivePricingTable } from "../InclusivePriceViews";
import useCardLayout from "../../components/useCardLayout";
import StackedRowCards from "../../components/StackedRowCards";
import { buildModelQuickstartSnippets, ProviderLogoBadge } from "./providerBrand";
import GatewayEndpointAlert from "./GatewayEndpointAlert";
import { isPlaceholderEndpoint, resolveModelEndpoint } from "./endpointResolver";

const DASH = "—";

export function capabilityBadges(row) {
  const m = row.model || {};
  const caps = new Set(Array.isArray(row.capabilities) ? row.capabilities : []);
  const inputs = Array.isArray(m.input_modalities) ? m.input_modalities : [];
  const params = Array.isArray(m.supported_parameters)
    ? m.supported_parameters
    : [];

  const list = [];
  const seen = new Set();
  const add = (key, label) => {
    if (seen.has(key)) return;
    seen.add(key);
    list.push({ key, label });
  };

  CAPABILITIES.forEach((c) => {
    if (caps.has(c.key)) add(c.key, c.label);
  });

  if (inputs.includes("image")) {
    add("vision", "Vision");
  }
  if (params.includes("tools")) {
    add("tools", "Tool Calling");
  }
  if (params.includes("reasoning")) {
    add("reasoning", "Reasoning");
  }
  if (params.includes("response_format")) {
    add("structured_outputs", "JSON Mode");
  }
  if (params.includes("stream")) {
    add("streaming", "Streaming");
  }
  return list;
}

function finitePositiveOrZero(value) {
  if (value == null || value === "") return null;
  const n = Number(value);
  return Number.isFinite(n) && n >= 0 ? n : null;
}

function resolveModelPricingPerMillion(row) {
  const m = row?.model || {};
  const inputPrice =
    finitePositiveOrZero(m.input_per_mtok) ??
    finitePositiveOrZero(m.pricing?.input_per_m_tokens) ??
    (m.prices?.prompt != null && Number.isFinite(Number(m.prices.prompt))
      ? Number(m.prices.prompt) * 1e6
      : null) ??
    finitePositiveOrZero(row?.input);
  const outputPrice =
    finitePositiveOrZero(m.output_per_mtok) ??
    finitePositiveOrZero(m.pricing?.output_per_m_tokens) ??
    (m.prices?.completion != null && Number.isFinite(Number(m.prices.completion))
      ? Number(m.prices.completion) * 1e6
      : null) ??
    finitePositiveOrZero(row?.output);
  return { inputPrice, outputPrice };
}

function HeroCard({ row, onTryInPlayground }) {
  const m = row.model || {};
  const badges = capabilityBadges(row);
  const { inputPrice, outputPrice } = resolveModelPricingPerMillion(row);
  const priceDisplay =
    inputPrice != null || outputPrice != null
      ? `$${Number(inputPrice ?? 0).toFixed(2).replace(/\.00$/, "")} / $${Number(outputPrice ?? 0).toFixed(2).replace(/\.00$/, "")}`
      : DASH;

  const contextTokens = row.context ?? m.context_length ?? m.context_window ?? null;
  const maxOutputTokens = row.maxOutput ?? m.max_output_tokens ?? null;
  const measuredTtft =
    m.median_ttft_ms != null &&
    Number.isFinite(Number(m.median_ttft_ms)) &&
    Number(m.median_ttft_ms) > 0
      ? Number(m.median_ttft_ms)
      : null;

  const kpis = [
    {
      label: "Context Window",
      value: contextTokens ? `${formatTokenCount(contextTokens)} tokens` : DASH,
      sub: !contextTokens
        ? "Not reported"
        : Array.isArray(m.input_modalities) && m.input_modalities.length
          ? `Input: ${m.input_modalities.join(", ")}`
          : "Reported by provider catalog",
    },
    {
      label: "Max Output",
      value: maxOutputTokens ? `${formatTokenCount(maxOutputTokens)} tokens` : DASH,
      sub: maxOutputTokens ? "Maximum completion tokens" : "Not reported",
    },
    {
      label: "Input / Output (per 1M)",
      value: priceDisplay,
      sub:
        inputPrice != null || outputPrice != null
          ? row.uncatalogued
            ? "Gateway pricing"
            : "Catalog pricing"
          : "Not reported",
    },
    {
      label: "Median TTFT",
      value: measuredTtft != null ? `${Math.round(measuredTtft)} ms` : DASH,
      sub:
        measuredTtft != null
          ? "Measured from gateway traffic"
          : "No live traffic yet",
    },
  ];

  return (
    <Box
      data-testid="model-overview-hero"
      sx={(theme) => ({
        p: 2.5,
        borderRadius: 2,
        border: "1px solid",
        borderColor: "divider",
        background:
          theme.palette.mode === "dark"
            ? `linear-gradient(135deg, ${alpha(theme.palette.primary.main, 0.12)} 0%, ${theme.palette.background.paper} 55%)`
            : `linear-gradient(135deg, ${alpha(theme.palette.primary.main, 0.06)} 0%, ${theme.palette.background.paper} 55%)`,
        display: "flex",
        flexDirection: "column",
        gap: 2,
      })}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: { xs: "flex-start", sm: "center" },
          justifyContent: "space-between",
          flexDirection: { xs: "column", sm: "row" },
          gap: 2,
        }}
      >
        <Box sx={{ display: "flex", alignItems: "flex-start", gap: 1.75, minWidth: 0 }}>
          <ProviderLogoBadge vendor={row.vendorName || row.model?.provider} modelId={row.id} size={48} />
          <Box sx={{ minWidth: 0 }}>
            <Box sx={{ display: "flex", alignItems: "center", gap: 1, flexWrap: "wrap" }}>
              <Typography typography="m1" fontWeight={600} color="text.primary">
                {row.name}
              </Typography>
              <Chip
                size="small"
                label={row.vendorName || row.id.split("/")[0]}
                variant="outlined"
              />
            </Box>
            <Box sx={{ display: "inline-flex", alignItems: "center", gap: 0.5, mt: 0.25 }}>
              <Mono sx={{ color: "text.secondary", fontSize: 12 }}>{row.id}</Mono>
              <CopyButton text={row.id} label="Copy model ID" message="Model ID copied" />
            </Box>
            {m.description && (
              <Typography typography="s2" color="text.secondary" sx={{ mt: 0.75, maxWidth: 740 }}>
                {plainDescription(m.description)}
              </Typography>
            )}
          </Box>
        </Box>

        {onTryInPlayground && (
          <Button
            variant="contained"
            color="primary"
            size="medium"
            onClick={onTryInPlayground}
            data-testid="overview-try-playground-cta"
            sx={{ flexShrink: 0, px: 2.5 }}
          >
            Try in Playground →
          </Button>
        )}
      </Box>

      {/* Capability pills (strictly from reported catalog capabilities) */}
      {badges.length > 0 && (
        <Box
          data-testid="model-hero-capabilities"
          sx={{ display: "flex", flexWrap: "wrap", gap: 0.75 }}
        >
          {badges.map((b) => (
            <Chip
              key={b.key || b.label}
              size="small"
              variant="outlined"
              label={b.label}
            />
          ))}
        </Box>
      )}

      {/* 4 KPI Cards */}
      <Box
        sx={{
          display: "grid",
          gap: 1.5,
          gridTemplateColumns: {
            xs: "repeat(2, minmax(0, 1fr))",
            md: "repeat(4, minmax(0, 1fr))",
          },
        }}
      >
        {kpis.map((k) => (
          <Box
            key={k.label}
            sx={{
              p: 1.5,
              borderRadius: 1.5,
              border: "1px solid",
              borderColor: "divider",
              bgcolor: "background.paper",
            }}
          >
            <Typography typography="s3" color="text.secondary" fontWeight={500}>
              {k.label}
            </Typography>
            <Typography
              typography="m2"
              fontWeight={600}
              sx={{ mt: 0.25, fontVariantNumeric: "tabular-nums" }}
            >
              {k.value}
            </Typography>
            <Typography typography="s3" color="text.secondary" noWrap>
              {k.sub}
            </Typography>
          </Box>
        ))}
      </Box>
    </Box>
  );
}

HeroCard.propTypes = {
  row: PropTypes.object.isRequired,
  onTryInPlayground: PropTypes.func,
};

function QuickstartCodeCard({
  row,
  baseUrl,
  endpoint: endpointProp,
  reportedBaseUrl,
  hosted,
  deploymentModeConfirmed,
}) {
  const [lang, setLang] = useState("python");
  const [copied, setCopied] = useState(false);
  const resolvedEndpoint = resolveModelEndpoint({
    endpoint: endpointProp,
    baseUrl,
    hosted,
    deploymentModeConfirmed,
  });
  const showEndpointHint = isPlaceholderEndpoint(resolvedEndpoint);
  const snippets = buildModelQuickstartSnippets({
    modelId: row.id,
    baseUrl: resolvedEndpoint.url,
  });
  const current = snippets[lang];

  const handleCopy = () => {
    if (navigator?.clipboard?.writeText) {
      navigator.clipboard.writeText(current.code).catch(() => {});
    }
    setCopied(true);
    setTimeout(() => setCopied(false), 1600);
  };

  return (
    <Box
      data-testid="model-quickstart-code"
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1.5,
        overflow: "hidden",
        bgcolor: "background.paper",
      }}
    >
      <Box
        sx={{
          px: 2,
          pt: 1.25,
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          flexWrap: "wrap",
          gap: 1,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Box sx={{ display: "flex", alignItems: "center", gap: 2, flexWrap: "wrap" }}>
          <Typography typography="s1" fontWeight={600} sx={{ pb: 1 }}>
            Quickstart
          </Typography>
          <CustomTabs
            value={lang}
            onChange={(_, v) => setLang(v)}
          >
            {Object.entries(snippets).map(([key, item]) => (
              <Tab
                key={key}
                value={key}
                label={item.label}
                data-testid={`quickstart-tab-${key}`}
              />
            ))}
          </CustomTabs>
        </Box>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={handleCopy}
          sx={{ mb: 1 }}
          data-testid="quickstart-copy-btn"
        >
          {copied ? "Copied!" : "Copy code"}
        </Button>
      </Box>
      <Box
        component="pre"
        sx={{
          m: 0,
          p: 2,
          bgcolor: "background.neutral",
          color: "text.primary",
          fontFamily: GATEWAY_MONO,
          fontSize: 12,
          lineHeight: 1.6,
          overflowX: "auto",
        }}
      >
        {current.code}
      </Box>
      {showEndpointHint && (
        <Box sx={{ px: 2, pt: 1.25 }}>
          <GatewayEndpointAlert
            endpoint={resolvedEndpoint}
            reportedBaseUrl={reportedBaseUrl ?? baseUrl}
            deploymentModeConfirmed={deploymentModeConfirmed}
            testId="quickstart-endpoint-note"
          />
        </Box>
      )}
      <Box
        data-testid="quickstart-key-hint"
        sx={{
          px: 2,
          py: 1,
          borderTop: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
        }}
      >
        <Typography typography="s3" color="text.secondary">
          Set{" "}
          <Box component="code" sx={{ fontFamily: GATEWAY_MONO }}>
            AGENTCC_API_KEY
          </Box>{" "}
          to a gateway key (starts with{" "}
          <Box component="code" sx={{ fontFamily: GATEWAY_MONO }}>
            sk-agentcc-
          </Box>
          ) from Gateway keys.
        </Typography>
      </Box>
    </Box>
  );
}

QuickstartCodeCard.propTypes = {
  row: PropTypes.object.isRequired,
  baseUrl: PropTypes.string,
  endpoint: PropTypes.object,
  reportedBaseUrl: PropTypes.string,
  hosted: PropTypes.bool,
  deploymentModeConfirmed: PropTypes.bool,
};

function Pricing({ row }) {
  const sold = row.access === ACCESS.MANAGED || row.access === ACCESS.BOTH;
  if (sold && hasInclusivePrice(row.model)) {
    return (
      <Section title="Pricing">
        <InclusivePricingTable model={row.model} />
      </Section>
    );
  }
  const rows = pricingRows(row.model, { sold });
  const perRequest = perRequestPrices(row.model, { sold });
  const hasPrice = rows.length > 0;
  return (
    <Section
      title="Pricing"
      note={
        sold
          ? "Provider list price per 1M tokens, drawn from your model usage balance. With your own key, your provider bills you directly."
          : row.accessReason
      }
    >
      {hasPrice ? (
        <FactGrid
          rowData={rows.map((r) => ({ ...r, key: r.label }))}
          columnDefs={pricingColumns(sold)}
        />
      ) : (
        <Typography typography="s2" color="text.secondary">
          {row.model.state === "blocked"
            ? "Pricing is unavailable for this model."
            : "The catalog lists no per-token price for this model."}
        </Typography>
      )}
      {perRequest.map((p) => (
        <Typography key={p.label} typography="s2" color="text.secondary">
          {p.label}: {formatPerMillion(p.provider)}
        </Typography>
      ))}
    </Section>
  );
}

Pricing.propTypes = {
  row: PropTypes.object.isRequired,
};

const WRAP_CELL = { lineHeight: 1.3, minWidth: 0, whiteSpace: "normal" };
const wrapping = {
  autoHeight: true,
  cellStyle: { ...FACT_CELL, paddingTop: 8, paddingBottom: 8 },
};

const routeBilling = (route) =>
  route.managed
    ? `${MANAGED_MODE_LABEL}, at the listed price`
    : `${OWN_KEY_LABEL}, billed by your provider`;

function routeColumns(row) {
  const endpoints = row.model?.endpoints_count ?? 0;
  return [
    {
      field: "label",
      headerName: "Route",
      flex: 1.3,
      minWidth: 150,
      ...wrapping,
      cellRenderer: ({ data }) => (
        <Box sx={WRAP_CELL}>
          <FactText>{data.label}</FactText>
          <FactText secondary>
            {data.managed
              ? `${endpoints} upstream endpoint${endpoints === 1 ? "" : "s"}`
              : OWN_KEY_LABEL}
          </FactText>
        </Box>
      ),
    },
    {
      field: "sendAs",
      headerName: "Send model",
      flex: 1.3,
      minWidth: 150,
      ...wrapping,
      cellRenderer: ({ value }) => (
        <Box sx={WRAP_CELL}>
          <Mono>{value}</Mono>
        </Box>
      ),
    },
    {
      field: "billing",
      headerName: "Billing",
      flex: 1.3,
      minWidth: 150,
      ...wrapping,
      valueGetter: ({ data }) => routeBilling(data),
      cellRenderer: ({ data, value }) => (
        <Box sx={WRAP_CELL}>
          <FactText>{value}</FactText>
          {!data.on && (
            <FactText sx={{ color: "warning.main" }}>
              {data.managed ? "Off for your organization" : data.statusReason || "Not synced to the gateway"}
            </FactText>
          )}
        </Box>
      ),
    },
  ];
}

function RouteCards({ row, routes }) {
  const endpoints = row.model?.endpoints_count ?? 0;
  return (
    <StackedRowCards
      aria-label="Routes"
      rows={routes}
      getId={(route) => route.key}
      renderTitle={(route) => route.label}
      renderMeta={(route) => [
        <>
          Send model <Mono sx={{ fontSize: 12 }}>{route.sendAs}</Mono>
        </>,
        routeBilling(route),
        route.managed
          ? `${endpoints} upstream endpoint${endpoints === 1 ? "" : "s"}`
          : null,
      ]}
      renderStatus={(route) =>
        route.on ? null : (
          <Box
            component="span"
            sx={{
              fontSize: 12,
              fontWeight: 500,
              color: "warning.main",
              maxWidth: 140,
              textAlign: "right",
            }}
          >
            {route.managed
              ? "Off for your organization"
              : route.statusReason || "Not synced to the gateway"}
          </Box>
        )
      }
    />
  );
}

RouteCards.propTypes = {
  row: PropTypes.object.isRequired,
  routes: PropTypes.array.isRequired,
};

function Routes({ row, routes }) {
  const cards = useCardLayout();
  return (
    <Section
      title="Routes"
      note="How this gateway reaches the model for your organization."
    >
      {routes.length && cards ? (
        <RouteCards row={row} routes={routes} />
      ) : routes.length ? (
        <FactGrid rowData={routes} columnDefs={routeColumns(row)} />
      ) : (
        <Typography typography="s2" color="text.secondary">
          {row.accessReason} To call it, add a provider that serves it with your
          own key under{" "}
          <Link component={RouterLink} href={paths.dashboard.gateway.providers}>
            Providers
          </Link>
          .
        </Typography>
      )}
    </Section>
  );
}

Routes.propTypes = {
  row: PropTypes.object.isRequired,
  routes: PropTypes.array.isRequired,
};

function Capabilities({ row }) {
  const params = Array.isArray(row.model.supported_parameters)
    ? row.model.supported_parameters
    : [];
  const caps = CAPABILITIES.filter((c) => row.capabilities.includes(c.key));
  return (
    <Section title="Capabilities">
      {caps.length ? (
        <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.75 }}>
          {caps.map((c) => (
            <Tooltip key={c.key} title={c.description} arrow>
              <Chip size="small" variant="outlined" label={c.label} />
            </Tooltip>
          ))}
        </Box>
      ) : (
        <Typography typography="s2" color="text.secondary">
          This model reports no extra capabilities.
        </Typography>
      )}
      {params.length > 0 && (
        <Box>
          <Typography typography="s2" color="text.secondary" mb={0.5}>
            Supported request parameters
          </Typography>
          <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.5 }}>
            {params.map((p) => (
              <Chip
                key={p}
                size="small"
                variant="outlined"
                label={p}
                sx={{ fontFamily: GATEWAY_MONO }}
              />
            ))}
          </Box>
        </Box>
      )}
    </Section>
  );
}

Capabilities.propTypes = { row: PropTypes.object.isRequired };

export function OrgServedOverview({
  row,
  baseUrl,
  endpoint,
  reportedBaseUrl,
  hosted,
  deploymentModeConfirmed,
  onTryInPlayground,
}) {
  const routes = modelRoutes(row);
  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 2 }}>
      <HeroCard row={row} onTryInPlayground={onTryInPlayground} />
      <QuickstartCodeCard
        row={row}
        baseUrl={baseUrl}
        endpoint={endpoint}
        reportedBaseUrl={reportedBaseUrl}
        hosted={hosted}
        deploymentModeConfirmed={deploymentModeConfirmed}
      />
      <Box
        sx={{
          display: "grid",
          gap: 1.5,
          gridTemplateColumns: {
            xs: "minmax(0, 1fr)",
            md: "repeat(2, minmax(0, 1fr))",
          },
          alignItems: "start",
        }}
      >
        <Routes row={row} routes={routes} />
        <ModelHealth routes={routes} modelId={row.id} />
      </Box>
    </Box>
  );
}

OrgServedOverview.propTypes = {
  row: PropTypes.object.isRequired,
  baseUrl: PropTypes.string,
  endpoint: PropTypes.object,
  reportedBaseUrl: PropTypes.string,
  hosted: PropTypes.bool,
  deploymentModeConfirmed: PropTypes.bool,
  onTryInPlayground: PropTypes.func,
};

export default function ModelOverview({
  row,
  baseUrl,
  endpoint,
  reportedBaseUrl,
  hosted,
  deploymentModeConfirmed,
  onTryInPlayground,
}) {
  const routes = modelRoutes(row);
  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 2 }}>
      <HeroCard row={row} onTryInPlayground={onTryInPlayground} />
      <QuickstartCodeCard
        row={row}
        baseUrl={baseUrl}
        endpoint={endpoint}
        reportedBaseUrl={reportedBaseUrl}
        hosted={hosted}
        deploymentModeConfirmed={deploymentModeConfirmed}
      />
      <Box
        sx={{
          display: "grid",
          gap: 1.5,
          gridTemplateColumns: {
            xs: "minmax(0, 1fr)",
            md: "repeat(2, minmax(0, 1fr))",
          },
          alignItems: "start",
        }}
      >
        <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5, minWidth: 0 }}>
          <Pricing row={row} />
          <Capabilities row={row} />
        </Box>
        <Box sx={{ display: "flex", flexDirection: "column", gap: 1.5, minWidth: 0 }}>
          <Routes row={row} routes={routes} />
          <ModelHealth routes={routes} modelId={row.id} />
        </Box>
      </Box>
    </Box>
  );
}

ModelOverview.propTypes = {
  row: PropTypes.object.isRequired,
  baseUrl: PropTypes.string,
  endpoint: PropTypes.object,
  reportedBaseUrl: PropTypes.string,
  hosted: PropTypes.bool,
  deploymentModeConfirmed: PropTypes.bool,
  onTryInPlayground: PropTypes.func,
};
