import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import CircularProgress from "@mui/material/CircularProgress";
import IconButton from "@mui/material/IconButton";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import { useTheme } from "@mui/material/styles";

import StackedRowCards from "../components/StackedRowCards";
import { GatewayStatusChip, LogoMark } from "../components/frame";
import GatewayAdminOnly from "../components/GatewayAdminOnly";
import FaIcon from "./ui/FaIcon";
import { maskedKey } from "./maskedKey";
import {
  SHARED_BYOK_SURFACES,
  providerBrandFor,
  providerBrandSrc,
} from "./providerBrands";
import { apiFormatLabel } from "./utils";
import {
  endpointLabel,
  formatCount,
  formatErrorRate,
  formatLatency,
  formatRecentFailures,
  PROVIDER_STATUS,
} from "./provider-rows";

function CardActions({ row, canWrite, testing, onTest, onEdit, onRemove }) {
  const action = (label, icon, onClick) => {
    const button = (
      <IconButton
        size="medium"
        aria-label={`${label} provider ${row.name}`}
        onClick={(event) => {
          event.stopPropagation();
          onClick(row);
        }}
        disabled={!canWrite}
      >
        <FaIcon name={icon} />
      </IconButton>
    );
    return canWrite ? (
      <Tooltip title={label}>{button}</Tooltip>
    ) : (
      <GatewayAdminOnly allowed={false}>{button}</GatewayAdminOnly>
    );
  };
  return (
    <Box
      onKeyDown={(event) => event.stopPropagation()}
      sx={{ display: "flex", alignItems: "center", gap: "4px" }}
    >
      {onTest &&
        (() => {
          const credentialId = canWrite ? row?.config?.id : null;
          const button = (
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={!canWrite || !credentialId || testing}
              aria-label={`Test provider ${row.name}`}
              onClick={(event) => {
                event.stopPropagation();
                onTest(row);
              }}
              sx={{
                minWidth: 0,
                px: 1,
                py: 0.25,
                borderColor: "divider",
              }}
            >
              {testing ? <CircularProgress size={12} /> : "Test"}
            </Button>
          );
          return canWrite ? (
            <Tooltip
              title={
                credentialId
                  ? "Verify live provider connectivity"
                  : "Saved credential ID unavailable"
              }
            >
              <span>{button}</span>
            </Tooltip>
          ) : (
            <GatewayAdminOnly allowed={false}>{button}</GatewayAdminOnly>
          );
        })()}
      {action("Edit", "edit", onEdit)}
      {action("Remove", "delete", onRemove)}
    </Box>
  );
}

CardActions.propTypes = {
  row: PropTypes.object.isRequired,
  canWrite: PropTypes.bool,
  testing: PropTypes.bool,
  onTest: PropTypes.func,
  onEdit: PropTypes.func.isRequired,
  onRemove: PropTypes.func.isRequired,
};

export default function ProviderCards({
  rows,
  canWrite,
  testingId,
  testResults,
  onTest,
  onOpen,
  onEdit,
  onRemove,
}) {
  const theme = useTheme();

  return (
    <StackedRowCards
      aria-label="Providers"
      rows={rows || []}
      getId={(p) => p.id}
      onOpen={(p) => onOpen(p.id)}
      renderTitle={(p) => {
        const brand = providerBrandFor(p.name, p.apiFormat);
        const src = providerBrandSrc(brand, theme.palette.mode);
        const preview = maskedKey(p.config?.key_hint);
        return (
          <Box
            sx={{ display: "flex", alignItems: "center", gap: 1, minWidth: 0 }}
          >
            <LogoMark
              name={p.displayName}
              src={src}
              size={24}
              framed
              surface={
                src && !brand?.darkSrc ? theme.palette.common.white : undefined
              }
              initials={brand?.initials}
            />
            <Typography variant="subtitle2" noWrap sx={{ fontWeight: 600 }}>
              {p.displayName}
            </Typography>
            {preview && (
              <Typography variant="caption" color="text.secondary" noWrap>
                {preview}
              </Typography>
            )}
          </Box>
        );
      }}
      renderMeta={(p) => {
        const testResult = testResults?.[p.name];
        return [
          testResult ? testResult.label : p.statusReason || null,
          endpointLabel(p.baseUrl),
          [
            apiFormatLabel(p.apiFormat),
            `${p.models?.length ?? 0} model${p.models?.length === 1 ? "" : "s"}`,
          ]
            .filter(Boolean)
            .join(" · "),
          `Shared: ${SHARED_BYOK_SURFACES.join(" · ")}`,
          `${formatCount(p.requests)} requests · ${formatLatency(p.avgLatencyMs)} · ${formatErrorRate(p.errorRate)} errors`,
          `Recent failures (5 min): ${formatRecentFailures(p.recentFailures, p.recentCalls)}`,
        ];
      }}
      renderStatus={(p) => {
        const status = PROVIDER_STATUS[p.status] || PROVIDER_STATUS.unknown;
        return (
          <Box
            data-card-status
            sx={{ display: "flex", alignItems: "center", gap: "4px" }}
          >
            <GatewayStatusChip tone={status.tone} label={status.label} />
            <CardActions
              row={p}
              canWrite={canWrite}
              testing={testingId === p.name}
              onTest={onTest}
              onEdit={onEdit}
              onRemove={onRemove}
            />
          </Box>
        );
      }}
    />
  );
}

ProviderCards.propTypes = {
  rows: PropTypes.array,
  canWrite: PropTypes.bool,
  testingId: PropTypes.string,
  testResults: PropTypes.object,
  onTest: PropTypes.func,
  onOpen: PropTypes.func.isRequired,
  onEdit: PropTypes.func.isRequired,
  onRemove: PropTypes.func.isRequired,
};
