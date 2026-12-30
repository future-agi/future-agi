import React from "react";
import PropTypes from "prop-types";
import Backdrop from "@mui/material/Backdrop";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import CircularProgress from "@mui/material/CircularProgress";
import Typography from "@mui/material/Typography";
import { alpha, useTheme } from "@mui/material/styles";

import Iconify from "src/components/iconify";

import AppLogo from "./AppLogo";

// Branded Future AGI emblem using theme tokens (safe in Light & Dark modes).
export function FutureAgiMark({ size = 44 }) {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";
  return (
    <Box
      aria-hidden="true"
      sx={{
        width: size,
        height: size,
        borderRadius: 1.5,
        display: "inline-flex",
        alignItems: "center",
        justifyContent: "center",
        flexShrink: 0,
        border: "1px solid",
        borderColor: alpha(theme.palette.primary.main, isDark ? 0.45 : 0.28),
        bgcolor: alpha(theme.palette.primary.main, isDark ? 0.2 : 0.1),
        color: "primary.main",
      }}
    >
      <svg
        width={Math.round(size * 0.56)}
        height={Math.round(size * 0.56)}
        viewBox="0 0 24 24"
        fill="none"
        xmlns="http://www.w3.org/2000/svg"
      >
        <path
          d="M12 2.5L20.5 7.4V16.6L12 21.5L3.5 16.6V7.4L12 2.5Z"
          stroke="currentColor"
          strokeWidth="1.9"
          strokeLinejoin="round"
        />
        <path
          d="M12 7.2L16.2 9.6V14.4L12 16.8L7.8 14.4V9.6L12 7.2Z"
          fill="currentColor"
        />
      </svg>
    </Box>
  );
}

FutureAgiMark.propTypes = {
  size: PropTypes.number,
};

// Sleek dual-logo transition overlay shown while a 1-click OAuth redirect leaves
// for the vendor consent page. Preserves 1-click (never adds a second confirm).
export default function BrandedRedirectOverlay({
  app,
  authorizeUrl,
  onCancel,
}) {
  const theme = useTheme();
  const isDark = theme.palette.mode === "dark";
  if (!app) return null;
  const appName = app.name || app.id;

  return (
    <Backdrop
      open
      role="status"
      aria-live="polite"
      data-testid="oauth-redirect-overlay"
      sx={{
        zIndex: (t) => t.zIndex.modal + 20,
        bgcolor: alpha(theme.palette.background.default, isDark ? 0.84 : 0.8),
        backdropFilter: "blur(6px)",
        p: 2,
      }}
    >
      <Box
        sx={{
          width: "100%",
          maxWidth: 420,
          p: 3,
          borderRadius: 2,
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
          display: "flex",
          flexDirection: "column",
          alignItems: "center",
          textAlign: "center",
          gap: 2,
        }}
      >
        {/* Dual Future AGI <-> App brand lockup */}
        <Box
          sx={{
            display: "inline-flex",
            alignItems: "center",
            gap: 1.5,
          }}
        >
          <FutureAgiMark size={48} />
          <Box
            sx={{
              display: "inline-flex",
              alignItems: "center",
              gap: 0.5,
              color: "text.secondary",
            }}
          >
            <Box
              component="span"
              sx={{
                width: 14,
                height: 2,
                borderRadius: 1,
                bgcolor: "divider",
              }}
            />
            <Iconify
              icon="solar:arrow-right-linear"
              width={16}
              sx={{ color: "primary.main" }}
            />
            <Box
              component="span"
              sx={{
                width: 14,
                height: 2,
                borderRadius: 1,
                bgcolor: "divider",
              }}
            />
          </Box>
          <AppLogo app={app} size={48} />
        </Box>

        <Box sx={{ display: "flex", flexDirection: "column", gap: 0.75 }}>
          <Typography
            component="h2"
            typography="m3"
            fontWeight="fontWeightSemiBold"
            color="text.primary"
          >
            {`Taking you to ${appName} to approve access.`}
          </Typography>
          <Typography typography="s2" color="text.secondary">
            Managed by Future AGI · You will return straight to your{" "}
            {appName} MCP page after approving.
          </Typography>
        </Box>

        <Box
          sx={{
            display: "inline-flex",
            alignItems: "center",
            gap: 1,
            color: "text.secondary",
          }}
        >
          <CircularProgress size={16} />
          <Typography typography="s3" color="text.secondary">
            Opening secure sign-in…
          </Typography>
        </Box>

        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            gap: 1,
            flexWrap: "wrap",
          }}
        >
          {authorizeUrl && (
            <Button
              size="small"
              variant="outlined"
              color="primary"
              component="a"
              href={authorizeUrl}
              data-testid="oauth-redirect-manual-link"
            >
              Continue now
            </Button>
          )}
          {typeof onCancel === "function" && (
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              onClick={onCancel}
            >
              Cancel
            </Button>
          )}
        </Box>
      </Box>
    </Backdrop>
  );
}

BrandedRedirectOverlay.propTypes = {
  app: PropTypes.shape({
    id: PropTypes.string,
    name: PropTypes.string,
  }),
  authorizeUrl: PropTypes.string,
  onCancel: PropTypes.func,
};
