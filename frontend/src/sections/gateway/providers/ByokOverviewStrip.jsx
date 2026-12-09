import React, { useMemo } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import ButtonBase from "@mui/material/ButtonBase";
import Typography from "@mui/material/Typography";
import { alpha, useTheme } from "@mui/material/styles";

import { LogoMark } from "../components/frame";
import { GatewayIcon } from "../shell/gateway-icons";
import {
  POPULAR_BYOK_PROVIDERS,
  PROVIDER_BRANDS,
  SHARED_BYOK_SURFACES,
  providerBrandSrc,
} from "./providerBrands";

function KpiCard({ label, value, detail, icon, accent, children }) {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";
  const tone = accent || theme.palette.primary.main;

  return (
    <Box
      sx={{
        p: 1.75,
        borderRadius: 1.5,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
        display: "flex",
        flexDirection: "column",
        justifyContent: "space-between",
        gap: 1,
        minWidth: 0,
      }}
    >
      <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
        <Box
          aria-hidden
          sx={{
            width: 26,
            height: 26,
            borderRadius: 1,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            bgcolor: alpha(tone, isDark ? 0.18 : 0.1),
            color: tone,
            flexShrink: 0,
          }}
        >
          <GatewayIcon name={icon} size={14} />
        </Box>
        <Typography
          variant="caption"
          color="text.secondary"
          sx={{ fontWeight: 600, fontSize: 12, lineHeight: 1.2 }}
          noWrap
        >
          {label}
        </Typography>
      </Box>

      {children || (
        <Box sx={{ display: "flex", flexDirection: "column", gap: 0.25 }}>
          <Typography
            variant="h6"
            color="text.primary"
            sx={{ fontWeight: 600, fontSize: 20, lineHeight: 1.2 }}
            noWrap
          >
            {value}
          </Typography>
          {detail && (
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ fontSize: 11.5 }}
              noWrap
            >
              {detail}
            </Typography>
          )}
        </Box>
      )}
    </Box>
  );
}

KpiCard.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.node,
  detail: PropTypes.string,
  icon: PropTypes.string.isRequired,
  accent: PropTypes.string,
  children: PropTypes.node,
};

/**
 * Unified BYOK overview strip: 4 compact KPI cards + 1-click Popular Providers
 * Quick-Connect strip with real offline brand SVGs.
 */
export default function ByokOverviewStrip({
  rows,
  existingProviders,
  canEdit,
  onQuickConnect,
}) {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";

  const connectedKeys = useMemo(() => {
    const keys = new Set();
    Object.keys(existingProviders || {}).forEach((k) =>
      keys.add(String(k).toLowerCase()),
    );
    (rows || []).forEach((r) => {
      if (r?.name) keys.add(String(r.name).toLowerCase());
      if (r?.id) keys.add(String(r.id).toLowerCase());
    });
    return keys;
  }, [existingProviders, rows]);

  const { connectedCount, totalModels, healthyCount } = useMemo(() => {
    const list = Array.isArray(rows) ? rows : [];
    const modelSet = new Set();
    let healthy = 0;
    list.forEach((row) => {
      (row.models || []).forEach((m) => modelSet.add(`${row.name}:${m}`));
      if (row.status === "healthy" || row.status === "too_few") healthy += 1;
    });
    return {
      connectedCount: list.length,
      totalModels: modelSet.size,
      healthyCount: healthy,
    };
  }, [rows]);

  const isProviderConnected = (presetId) => {
    if (presetId === "custom") return false;
    if (connectedKeys.has(presetId)) return true;
    for (const k of connectedKeys) {
      if (k === presetId || k.startsWith(`${presetId}-`) || k.startsWith(`${presetId}_`)) {
        return true;
      }
    }
    return false;
  };

  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 2 }}>
      {/* 4 Compact KPI Cards */}
      <Box
        data-testid="byok-kpi-strip"
        sx={{
          display: "grid",
          gridTemplateColumns: {
            xs: "1fr",
            sm: "repeat(2, minmax(0, 1fr))",
            md: "repeat(4, minmax(0, 1fr))",
          },
          gap: 1.5,
        }}
      >
        <KpiCard
          label="Connected Providers"
          value={connectedCount}
          detail={
            connectedCount === 0
              ? "Add your first BYOK key"
              : `${healthyCount} active in gateway`
          }
          icon="providers"
          accent={theme.palette.primary.main}
        />

        <KpiCard
          label="Available Models"
          value={totalModels}
          detail="Routable across all workspaces"
          icon="catalog"
          accent={theme.palette.info.main}
        />

        <KpiCard
          label="Shared Across"
          icon="routing"
          accent={theme.palette.secondary.main}
        >
          <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.6 }}>
            {SHARED_BYOK_SURFACES.map((surface) => (
              <Box
                key={surface}
                component="span"
                sx={{
                  px: 0.85,
                  py: 0.25,
                  borderRadius: 99,
                  fontSize: 11,
                  fontWeight: 600,
                  color: "text.primary",
                  bgcolor: isDark
                    ? alpha(theme.palette.common.white, 0.07)
                    : alpha(theme.palette.grey[500], 0.1),
                  border: "1px solid",
                  borderColor: "divider",
                }}
              >
                {surface}
              </Box>
            ))}
          </Box>
        </KpiCard>

        <KpiCard
          label="Key Security"
          icon="lock"
          accent={theme.palette.success.main}
        >
          <Box sx={{ display: "flex", flexDirection: "column", gap: 0.35 }}>
            <Box sx={{ display: "inline-flex", alignItems: "center", gap: 0.75 }}>
              <Box
                component="span"
                sx={{
                  width: 8,
                  height: 8,
                  borderRadius: "50%",
                  bgcolor: "success.main",
                  flexShrink: 0,
                }}
              />
              <Typography
                variant="subtitle2"
                color="success.main"
                sx={{ fontWeight: 600, fontSize: 14 }}
              >
                Encrypted at Rest
              </Typography>
            </Box>
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ fontSize: 11.5 }}
            >
              Write-only secrets · Masked in UI
            </Typography>
          </Box>
        </KpiCard>
      </Box>

      {/* 1-Click Popular Providers Quick-Connect Strip */}
      <Box
        data-testid="byok-popular-strip"
        sx={{
          p: { xs: 1.5, sm: 2 },
          borderRadius: 1.5,
          border: "1px solid",
          borderColor: "divider",
          bgcolor: isDark
            ? alpha(theme.palette.common.white, 0.015)
            : alpha(theme.palette.grey[500], 0.025),
          display: "flex",
          flexDirection: "column",
          gap: 1.5,
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            flexWrap: "wrap",
            gap: 1,
          }}
        >
          <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
            <Typography
              variant="subtitle2"
              color="text.primary"
              sx={{ fontWeight: 600, fontSize: 13.5 }}
            >
              Popular providers · 1-click connect
            </Typography>
            <Box
              component="span"
              sx={{
                px: 0.85,
                py: 0.15,
                borderRadius: 99,
                fontSize: 11,
                fontWeight: 600,
                color: "primary.main",
                bgcolor: alpha(
                  theme.palette.primary.main,
                  isDark ? 0.18 : 0.1,
                ),
              }}
            >
              BYOK
            </Box>
          </Box>
          <Typography variant="caption" color="text.secondary" sx={{ fontSize: 12 }}>
            Select any provider to add or manage its API key
          </Typography>
        </Box>

        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: {
              xs: "repeat(2, minmax(0, 1fr))",
              sm: "repeat(3, minmax(0, 1fr))",
              md: "repeat(4, minmax(0, 1fr))",
              lg: "repeat(6, minmax(0, 1fr))",
            },
            gap: 1.15,
          }}
        >
          {POPULAR_BYOK_PROVIDERS.map((item) => {
            const brand = PROVIDER_BRANDS[item.id];
            const src = providerBrandSrc(brand, theme.palette.mode);
            const connected = isProviderConnected(item.id);
            return (
              <ButtonBase
                key={item.id}
                disabled={!canEdit}
                onClick={() => onQuickConnect(item.id)}
                data-testid={`quick-connect-${item.id}`}
                sx={{
                  p: 1.25,
                  borderRadius: 1.25,
                  border: "1px solid",
                  borderColor: connected
                    ? alpha(theme.palette.success.main, isDark ? 0.4 : 0.35)
                    : "divider",
                  bgcolor: "background.paper",
                  textAlign: "left",
                  display: "flex",
                  flexDirection: "column",
                  alignItems: "stretch",
                  gap: 1,
                  opacity: canEdit ? 1 : 0.65,
                  transition:
                    "border-color 140ms ease, box-shadow 140ms ease, transform 140ms ease",
                  "&:hover": {
                    borderColor: connected ? "success.main" : "primary.main",
                    boxShadow: isDark
                      ? `0 0 0 1px ${alpha(
                          connected
                            ? theme.palette.success.main
                            : theme.palette.primary.main,
                          0.35,
                        )}`
                      : `0 3px 10px ${alpha(theme.palette.primary.main, 0.08)}`,
                  },
                }}
              >
                <Box sx={{ display: "flex", alignItems: "center", gap: 1 }}>
                  {src ? (
                    <LogoMark
                      name={item.label}
                      src={src}
                      size={28}
                      framed
                      surface={
                        !brand?.darkSrc ? theme.palette.common.white : undefined
                      }
                      initials={brand?.initials}
                    />
                  ) : (
                    <Box
                      aria-hidden
                      sx={{
                        width: 28,
                        height: 28,
                        borderRadius: 1,
                        display: "flex",
                        alignItems: "center",
                        justifyContent: "center",
                        bgcolor: alpha(
                          theme.palette.primary.main,
                          isDark ? 0.18 : 0.1,
                        ),
                        color: "primary.main",
                        flexShrink: 0,
                      }}
                    >
                      <GatewayIcon name="providers" size={14} />
                    </Box>
                  )}
                  <Typography
                    variant="body2"
                    color="text.primary"
                    sx={{
                      fontWeight: 600,
                      fontSize: 12.5,
                      overflow: "hidden",
                      textOverflow: "ellipsis",
                      whiteSpace: "nowrap",
                    }}
                  >
                    {item.label}
                  </Typography>
                </Box>

                <Box sx={{ display: "flex", alignItems: "center" }}>
                  {connected ? (
                    <Box
                      component="span"
                      sx={{
                        display: "inline-flex",
                        alignItems: "center",
                        gap: 0.6,
                        px: 0.85,
                        py: 0.2,
                        borderRadius: 99,
                        fontSize: 11,
                        fontWeight: 600,
                        color: "success.main",
                        bgcolor: alpha(
                          theme.palette.success.main,
                          isDark ? 0.18 : 0.1,
                        ),
                      }}
                    >
                      <Box
                        component="span"
                        sx={{
                          width: 6,
                          height: 6,
                          borderRadius: "50%",
                          bgcolor: "success.main",
                        }}
                      />
                      Connected
                    </Box>
                  ) : (
                    <Box
                      component="span"
                      sx={{
                        display: "inline-flex",
                        alignItems: "center",
                        gap: 0.4,
                        px: 0.85,
                        py: 0.2,
                        borderRadius: 99,
                        fontSize: 11,
                        fontWeight: 600,
                        color: "primary.main",
                        bgcolor: alpha(
                          theme.palette.primary.main,
                          isDark ? 0.16 : 0.08,
                        ),
                      }}
                    >
                      + Connect
                    </Box>
                  )}
                </Box>
              </ButtonBase>
            );
          })}
        </Box>
      </Box>
    </Box>
  );
}

ByokOverviewStrip.propTypes = {
  rows: PropTypes.array,
  existingProviders: PropTypes.object,
  canEdit: PropTypes.bool,
  onQuickConnect: PropTypes.func.isRequired,
};
