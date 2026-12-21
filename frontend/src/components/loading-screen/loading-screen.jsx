import React, { Suspense } from "react";
import PropTypes from "prop-types";

import Box from "@mui/material/Box";
import { useLocation } from "react-router";
import { alpha, useTheme } from "@mui/material/styles";

// Only shown after "use template"; the template drawer preloads it.
import { LazyLoadingTemplate as LoadingTemplate } from "src/sections/workbench/lazy-loading-template";
import Loader from "./loader";
import { withClassicDensity } from "src/theme/classic-density";

// ----------------------------------------------------------------------

function LoadingScreen({
  sx,
  variant = "rocket",
  compact = false,
  message: messageOverride,
  ...other
}) {
  const location = useLocation();

  if (location?.state?.fromOption === "use-template") {
    return (
      <Suspense
        fallback={
          <Box
            sx={{
              height: "100%",
              width: "100%",
              bgcolor: "background.paper",
              mt: "46px",
            }}
          />
        }
      >
        <LoadingTemplate sx={{ mt: "46px" }} />
      </Suspense>
    );
  }

  // Design system: a page or panel that is loading shows the simple loader.
  // A skeleton is only used where it copies the real layout, and that is
  // written by the screen itself. Under the spinner, one plain line says
  // Loading (and the message, when one is given), and the whole status fades
  // in after a moment as the loader does. `variant` is kept for callers;
  // every variant renders the same loader.
  return (
    <Box
      role="status"
      aria-live="polite"
      aria-busy="true"
      aria-label={messageOverride || "Loading"}
      data-variant={variant}
      sx={{
        width: 1,
        flexGrow: 1,
        minHeight: compact ? 120 : "60vh",
        display: "flex",
        flexDirection: "column",
        alignItems: "center",
        justifyContent: "center",
        animation: "loading-screen-in 0.2s ease-out 0.3s backwards",
        "@keyframes loading-screen-in": { from: { opacity: 0 } },
        ...sx,
      }}
      {...other}
    >
      <Loader
        role="presentation"
        aria-hidden="true"
        minHeight={0}
        sx={{ flexGrow: 0 }}
      />
      <Box
        sx={{
          textAlign: "center",
          typography: "body_sm",
          color: "text.secondary",
          py: 1,
        }}
      >
        Loading{"\u2026"}
        {messageOverride && (
          <Box component="span" sx={{ display: "block" }}>
            {messageOverride}
          </Box>
        )}
      </Box>
    </Box>
  );
}

LoadingScreen.propTypes = {
  sx: PropTypes.object,
  compact: PropTypes.bool,
  variant: PropTypes.oneOf(["rocket", "orbit"]),
  message: PropTypes.string,
};

// ---------------------------------------------------------------------------
// Futuristic orbital loader — used by `variant="orbit"` and exported for reuse.
// ---------------------------------------------------------------------------

export function OrbitLoader({ size = 120 }) {
  const theme = useTheme();
  const primary = theme.palette.primary.main;
  const faint = alpha(theme.palette.text.primary, 0.12);

  return (
    <Box
      sx={{
        position: "relative",
        width: size,
        height: size,
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        "@media (prefers-reduced-motion: reduce)": {
          "& .fagi-orbit-svg animateTransform, & .fagi-orbit-svg animate": {
            display: "none",
          },
        },
      }}
    >
      <svg
        width={size}
        height={size}
        viewBox="0 0 120 120"
        fill="none"
        style={{ position: "absolute", inset: 0 }}
        className="fagi-orbit-svg"
      >
        {/* Static inner ring */}
        <circle cx="60" cy="60" r="22" stroke={faint} strokeWidth="1" />

        {/* Middle orbit — dashes rotating */}
        <g>
          <circle
            cx="60"
            cy="60"
            r="40"
            stroke={primary}
            strokeWidth="1.5"
            strokeDasharray="6 10"
            opacity="0.7"
          />
          <animateTransform
            attributeName="transform"
            type="rotate"
            from="0 60 60"
            to="360 60 60"
            dur="3s"
            repeatCount="indefinite"
          />
        </g>

        {/* Outer orbit — rotating the opposite way */}
        <g>
          <circle
            cx="60"
            cy="60"
            r="54"
            stroke={faint}
            strokeWidth="1"
            strokeDasharray="2 6"
          />
          <animateTransform
            attributeName="transform"
            type="rotate"
            from="360 60 60"
            to="0 60 60"
            dur="9s"
            repeatCount="indefinite"
          />
        </g>

        {/* Traveling satellite dot on the middle orbit */}
        <g>
          <circle cx="100" cy="60" r="3" fill={primary}>
            <animate
              attributeName="opacity"
              values="0.6;1;0.6"
              dur="1.2s"
              repeatCount="indefinite"
            />
          </circle>
          <animateTransform
            attributeName="transform"
            type="rotate"
            from="0 60 60"
            to="360 60 60"
            dur="2s"
            repeatCount="indefinite"
          />
        </g>

        {/* Second satellite on outer orbit */}
        <g>
          <circle cx="60" cy="6" r="2" fill={primary} opacity="0.6" />
          <animateTransform
            attributeName="transform"
            type="rotate"
            from="0 60 60"
            to="-360 60 60"
            dur="4.5s"
            repeatCount="indefinite"
          />
        </g>
      </svg>

      {/* Center pulse */}
      <Box
        sx={{
          width: 14,
          height: 14,
          borderRadius: "50%",
          bgcolor: primary,
          boxShadow: `0 0 16px ${alpha(primary, 0.7)}`,
          animation: "fagi-orbit-pulse 1.8s ease-in-out infinite",
          "@keyframes fagi-orbit-pulse": {
            "0%, 100%": { transform: "scale(1)", opacity: 0.9 },
            "50%": { transform: "scale(1.25)", opacity: 1 },
          },
          "@media (prefers-reduced-motion: reduce)": {
            animation: "none",
          },
        }}
      />
    </Box>
  );
}

OrbitLoader.propTypes = {
  size: PropTypes.number,
};

// Small inline version used by `compact` and anywhere a quick dot pulse is wanted.
export function OrbitDots() {
  const theme = useTheme();
  const color = theme.palette.primary.main;
  return (
    <Box
      sx={{
        display: "flex",
        gap: "6px",
        "& span": {
          width: 7,
          height: 7,
          borderRadius: "50%",
          background: color,
          animation: "fagi-orbit-dot 1s ease-in-out infinite",
        },
        "& span:nth-of-type(2)": { animationDelay: "0.15s" },
        "& span:nth-of-type(3)": { animationDelay: "0.3s" },
        "@keyframes fagi-orbit-dot": {
          "0%, 100%": { transform: "translateY(0)", opacity: 0.5 },
          "50%": { transform: "translateY(-4px)", opacity: 1 },
        },
        "@media (prefers-reduced-motion: reduce)": {
          "& span": { animation: "none" },
        },
      }}
    >
      <span />
      <span />
      <span />
    </Box>
  );
}

// Loading states keep their pre-density look (8px spacing).
export default withClassicDensity(LoadingScreen);
