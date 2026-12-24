import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";
import { useTheme } from "@mui/material/styles";

import { LogoMark } from "../components/frame";
import {
  POPULAR_BYOK_PROVIDERS,
  PROVIDER_BRANDS,
  providerBrandSrc,
} from "./providerBrands";

/**
 * Popular providers, shown under the empty provider list: a flat list with an
 * outlined Connect per provider. The empty state above owns the primary action.
 */
export default function ByokOverviewStrip({
  rows,
  // eslint-disable-next-line no-unused-vars
  existingProviders,
  canEdit,
  onQuickConnect,
}) {
  const theme = useTheme();

  const connectedCount = Array.isArray(rows) ? rows.length : 0;

  if (connectedCount > 0) return null;

  return (
    <Box
      component="section"
      aria-label="Popular providers"
      data-testid="byok-popular-strip"
      sx={{ display: "flex", flexDirection: "column", gap: 1 }}
    >
      <Typography component="h2" typography="m3">
        Popular providers
      </Typography>
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: {
            xs: "minmax(0, 1fr)",
            sm: "repeat(2, minmax(0, 1fr))",
            md: "repeat(3, minmax(0, 1fr))",
          },
          columnGap: 3,
        }}
      >
        {POPULAR_BYOK_PROVIDERS.map((item) => {
          const brand = PROVIDER_BRANDS[item.id];
          const src = providerBrandSrc(brand, theme.palette.mode);
          return (
            <Box
              key={item.id}
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 1,
                minWidth: 0,
                py: 0.75,
                borderBottom: "1px solid",
                borderColor: "divider",
              }}
            >
              <LogoMark
                name={item.label}
                src={src || undefined}
                size={24}
                framed
                surface={
                  src && !brand?.darkSrc
                    ? theme.palette.common.white
                    : undefined
                }
                initials={brand?.initials}
              />
              <Typography typography="s1" noWrap sx={{ flex: 1, minWidth: 0 }}>
                {item.label}
              </Typography>
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                disabled={!canEdit}
                onClick={() => onQuickConnect(item.id)}
                data-testid={`quick-connect-${item.id}`}
                aria-label={`Connect ${item.label}`}
              >
                Connect
              </Button>
            </Box>
          );
        })}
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
