import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import { useTheme } from "@mui/material/styles";
import SvgColor from "src/components/svg-color";
import {
  GENERIC_PROVIDER_LOGO,
  resolveProviderLogo,
} from "./providerLogoCatalog";

/**
 * Consolidated provider / vendor mark for model pickers, chips, and headers.
 *
 * - Always uses bundled local SVGs/assets (never remote API URLs).
 * - Automatically adapts to dark and light mode (dedicated dark SVGs, Future AGI
 *   currentColor mask, or controlled dark-mode inversion).
 * - Cleanly falls back to either a neutral DS monogram tile or the bundled generic
 *   AI provider mark when an asset fails to load or a provider is unknown.
 */
export default function ProviderLogo({
  provider,
  model,
  size = 16,
  framed = false,
  fallback = "auto",
  initials: customInitials,
  sx,
}) {
  const theme = useTheme();
  const mode = theme?.palette?.mode === "dark" ? "dark" : "light";
  const [imgFailed, setImgFailed] = useState(false);

  const input =
    model && typeof model === "object"
      ? { ...model, ...(provider ? { provider } : {}) }
      : { provider: provider || "", model_name: typeof model === "string" ? model : "" };

  const spec = resolveProviderLogo(input, mode);

  useEffect(() => {
    setImgFailed(false);
  }, [spec.src, spec.kind, spec.id]);

  const innerSize = framed ? Math.max(12, Math.round(size * 0.65)) : size;
  const radius = size >= 32 ? 1.25 : size >= 20 ? 0.75 : 0.5;

  const wrapFramed = (child) => {
    if (!framed) {
      return (
        <Box
          component="span"
          aria-hidden="true"
          data-provider-logo={spec.id}
          sx={[
            {
              width: size,
              minWidth: size,
              height: size,
              minHeight: size,
              display: "inline-flex",
              alignItems: "center",
              justifyContent: "center",
              flexShrink: 0,
              overflow: "hidden",
              borderRadius: radius,
            },
            ...(Array.isArray(sx) ? sx : sx ? [sx] : []),
          ]}
        >
          {child}
        </Box>
      );
    }
    return (
      <Box
        component="span"
        aria-hidden="true"
        data-provider-logo={spec.id}
        sx={[
          {
            width: size,
            minWidth: size,
            height: size,
            minHeight: size,
            display: "inline-flex",
            alignItems: "center",
            justifyContent: "center",
            flexShrink: 0,
            overflow: "hidden",
            borderRadius: radius,
            border: "1px solid",
            borderColor: "divider",
            bgcolor: "background.paper",
          },
          ...(Array.isArray(sx) ? sx : sx ? [sx] : []),
        ]}
      >
        {child}
      </Box>
    );
  };

  if (spec.kind === "fagi") {
    return wrapFramed(
      <SvgColor
        src={spec.src}
        sx={{
          width: innerSize,
          height: innerSize,
          color: "text.primary",
          flexShrink: 0,
        }}
      />,
    );
  }

  const useGenericFallback =
    spec.kind === "fallback" &&
    (fallback === "generic" ||
      (fallback === "auto" &&
        (!spec.id || spec.id === "custom" || spec.id === "unknown")));

  if ((spec.kind === "image" || useGenericFallback) && spec.src && !imgFailed) {
    const src = useGenericFallback ? GENERIC_PROVIDER_LOGO : spec.src;
    return wrapFramed(
      <Box
        component="img"
        src={src}
        alt=""
        width={innerSize}
        height={innerSize}
        loading="lazy"
        referrerPolicy="no-referrer"
        onError={() => setImgFailed(true)}
        sx={{
          width: innerSize,
          minWidth: innerSize,
          height: innerSize,
          minHeight: innerSize,
          display: "block",
          objectFit: "contain",
          flexShrink: 0,
          ...(spec.invertInDark && { filter: "invert(1) brightness(2)" }),
        }}
      />,
    );
  }

  const rawInitials = customInitials || spec.initials || "AI";
  const displayInitials =
    size < 20 ? rawInitials.slice(0, 1) : rawInitials.slice(0, 2);

  return (
    <Box
      component="span"
      aria-hidden="true"
      data-provider-logo={spec.id}
      sx={[
        {
          width: size,
          height: size,
          display: "inline-flex",
          alignItems: "center",
          justifyContent: "center",
          flexShrink: 0,
          borderRadius: radius,
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.neutral",
          color: "text.secondary",
          fontSize: size >= 24 ? 11 : 10,
          fontWeight: 600,
          lineHeight: 1,
          userSelect: "none",
        },
        ...(Array.isArray(sx) ? sx : sx ? [sx] : []),
      ]}
    >
      {displayInitials}
    </Box>
  );
}

ProviderLogo.propTypes = {
  provider: PropTypes.oneOfType([PropTypes.string, PropTypes.array]),
  model: PropTypes.oneOfType([PropTypes.string, PropTypes.object]),
  size: PropTypes.number,
  framed: PropTypes.bool,
  fallback: PropTypes.oneOf(["auto", "monogram", "generic"]),
  initials: PropTypes.string,
  sx: PropTypes.oneOfType([PropTypes.object, PropTypes.array, PropTypes.func]),
};
