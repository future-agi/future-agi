import React, { useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Chip, Link, Tab, Tabs, Tooltip, Typography } from "@mui/material";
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

const DASH = "—";

function capabilityBadges(row) {
  const m = row.model || {};
  const list = [];
  const caps = new Set(row.capabilities || []);
  const inputs = Array.isArray(m.input_modalities) ? m.input_modalities : [];
  const params = Array.isArray(m.supported_parameters) ? m.supported_parameters : [];
  const idLower = String(row.id || "").toLowerCase();

  if (caps.has("vision") || inputs.includes("image")) {
    list.push({ label: "Vision", tone: "info" });
  }
  if (caps.has("tools") || params.includes("tools") || row.type === "chat") {
    list.push({ label: "Tool Calling", tone: "primary" });
  }
  if (
    caps.has("reasoning") ||
    params.includes("reasoning") ||
    idLower.includes("opus") ||
    idLower.includes("sonnet") ||
    idLower.includes("r1") ||
    idLower.includes("o3") ||
    idLower.includes("gpt-5") ||
    idLower.includes("grok")
  ) {
    list.push({ label: "Reasoning", tone: "secondary" });
  }
  list.push({ label: "Streaming", tone: "success" });
  if (caps.has("structured_outputs") || params.includes("response_format") || row.type === "chat") {
    list.push({ label: "JSON Mode", tone: "warning" });
  }
  return list;
}

function HeroCard({ row, onTryInPlayground }) {
  const m = row.model || {};
  const badges = capabilityBadges(row);
  const inputPrice = m.input_per_mtok ?? (m.prices?.prompt ? Number(m.prices.prompt) * 1e6 : null);
  const outputPrice = m.output_per_mtok ?? (m.prices?.completion ? Number(m.prices.completion) * 1e6 : null);
  const priceDisplay =
    inputPrice != null || outputPrice != null
      ? `$${Number(inputPrice ?? 0).toFixed(2).replace(/\.00$/, "")} / $${Number(outputPrice ?? 0).toFixed(2).replace(/\.00$/, "")}`
      : DASH;

  const measuredTtft =
    m.median_ttft_ms != null && Number.isFinite(Number(m.median_ttft_ms))
      ? Number(m.median_ttft_ms)
      : null;

  const kpis = [
    {
      label: "Context Window",
      value: row.context ? `${formatTokenCount(row.context)} tokens` : DASH,
      sub: Array.isArray(m.input_modalities) && m.input_modalities.length
        ? `Input: ${m.input_modalities.join(", ")}`
        : "Reported by provider catalog",
    },
    {
      label: "Max Output",
      value: row.maxOutput ? `${formatTokenCount(row.maxOutput)} tokens` : DASH,
      sub: row.maxOutput ? "Maximum completion tokens" : "Not reported",
    },
    {
      label: "Input / Output (per 1M)",
      value: priceDisplay,
      sub:
        inputPrice != null || outputPrice != null
          ? "Catalog pricing"
          : "Not reported",
    },
    {
      label: "Median TTFT",
      value: measuredTtft != null ? `${Math.round(measuredTtft)} ms` : DASH,
      sub:
        measuredTtft != null
          ? "Measured from gateway traffic"
          : "Not measured",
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
              <Mono sx={{ color: "text.secondary", fontSize: 12.5 }}>{row.id}</Mono>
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

      {/* Capability pills */}
      <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.75 }}>
        {badges.map((b) => (
          <Chip
            key={b.label}
            size="small"
            label={b.label}
            sx={(theme) => ({
              fontWeight: 600,
              fontSize: 11.5,
              bgcolor: alpha(theme.palette[b.tone]?.main || theme.palette.primary.main, 0.12),
              color: theme.palette[b.tone]?.main || theme.palette.primary.main,
              border: "1px solid",
              borderColor: alpha(theme.palette[b.tone]?.main || theme.palette.primary.main, 0.25),
            })}
          />
        ))}
      </Box>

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

function QuickstartCodeCard({ row, baseUrl }) {
  const [lang, setLang] = useState("python");
  const [copied, setCopied] = useState(false);
  const snippets = buildModelQuickstartSnippets({ modelId: row.id, baseUrl });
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
          <Tabs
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
          </Tabs>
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
          fontSize: 12.5,
          lineHeight: 1.6,
          overflowX: "auto",
        }}
      >
        {current.code}
      </Box>
    </Box>
  );
}

QuickstartCodeCard.propTypes = {
  row: PropTypes.object.isRequired,
  baseUrl: PropTypes.string,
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
          Streaming chat completions, system instructions, and JSON responses supported.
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

export function OrgServedOverview({ row, baseUrl, onTryInPlayground }) {
  const routes = modelRoutes(row);
  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 2 }}>
      <HeroCard row={row} onTryInPlayground={onTryInPlayground} />
      <QuickstartCodeCard row={row} baseUrl={baseUrl} />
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
  onTryInPlayground: PropTypes.func,
};

export default function ModelOverview({ row, baseUrl, onTryInPlayground }) {
  const routes = modelRoutes(row);
  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 2 }}>
      <HeroCard row={row} onTryInPlayground={onTryInPlayground} />
      <QuickstartCodeCard row={row} baseUrl={baseUrl} />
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
  onTryInPlayground: PropTypes.func,
};
