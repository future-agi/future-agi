import React from "react";
import PropTypes from "prop-types";
import { Box, List, ListItemButton, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { ATQL_FUNCTIONS, ATQL_PREDICATES } from "./atqlLanguage";

// What ATQL adds to a SELECT, listed above the datasets it filters. Standalone
// commands such as SHOW TREE replace a whole query, so they are in Examples.
export default function AtqlReference({ search = "", onInsert }) {
  const term = search.trim().toLowerCase();
  const matches = [...ATQL_PREDICATES, ...ATQL_FUNCTIONS].filter((item) =>
    `${item.example} ${item.description}`.toLowerCase().includes(term),
  );
  if (!matches.length) return null;
  return (
    <Box
      component="details"
      open={Boolean(term) || undefined}
      sx={{ borderTop: 1, borderBottom: 1, borderColor: "divider" }}
    >
      <Box
        component="summary"
        sx={{
          px: 2,
          py: 1.25,
          cursor: "pointer",
          listStyle: "none",
          display: "flex",
          alignItems: "center",
          gap: 1,
          typography: "s2",
          fontWeight: "fontWeightSemiBold",
          "&::-webkit-details-marker": { display: "none" },
          "[open] > & > svg": { transform: "rotate(90deg)" },
          "&:hover": { bgcolor: "action.hover" },
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "primary.main",
            outlineOffset: -2,
          },
        }}
      >
        <Iconify
          icon="solar:alt-arrow-right-linear"
          width={13}
          sx={{
            color: "text.secondary",
            flexShrink: 0,
            transition: "transform 120ms",
          }}
        />
        ATQL syntax
      </Box>
      <List dense disablePadding aria-label="ATQL syntax" sx={{ pb: 1 }}>
        {matches.map((item) => (
          <ListItemButton
            key={item.label}
            aria-label={`Insert ${item.label}`}
            onClick={() => onInsert(item.example)}
            sx={{
              display: "block",
              px: 2,
              py: 0.75,
              "&.Mui-focusVisible": {
                outline: "2px solid",
                outlineColor: "primary.main",
                outlineOffset: -2,
              },
            }}
          >
            <Typography
              sx={{
                typography: "s2",
                fontFamily: "monospace",
                overflowWrap: "anywhere",
              }}
            >
              {item.example}
            </Typography>
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              {item.description}
            </Typography>
          </ListItemButton>
        ))}
      </List>
    </Box>
  );
}
AtqlReference.propTypes = {
  search: PropTypes.string,
  onInsert: PropTypes.func.isRequired,
};
