import React from "react";
import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";
import Section from "src/components/section";

// A DS panel holding a key-value list (Panel and key-value spec): labels in
// text.tertiary, values in text.primary, 6 · 12 rows split by hairlines.
const PersonaInfoPanel = ({ title, rows, emptyText, testId }) => (
  <Section variant="panel" title={title} data-testid={testId}>
    {rows.length > 0 ? (
      <Box
        component="dl"
        sx={{
          m: -1.5,
          display: "grid",
          // One label width for every panel, so values line up down the drawer.
          gridTemplateColumns: "200px minmax(0, 1fr)",
        }}
      >
        {rows.map((row, index) => {
          const cellSx = {
            m: 0,
            px: 1.5,
            py: 0.75,
            borderBottom: index === rows.length - 1 ? 0 : "1px solid",
            borderColor: "divider",
          };
          return (
            <React.Fragment key={row.label}>
              <Typography
                component="dt"
                typography="s1"
                color="text.tertiary"
                sx={cellSx}
              >
                {row.label}
              </Typography>
              <Typography
                component="dd"
                typography="s1"
                color="text.primary"
                sx={{ ...cellSx, minWidth: 0, overflowWrap: "anywhere" }}
              >
                {row.value}
              </Typography>
            </React.Fragment>
          );
        })}
      </Box>
    ) : (
      <Typography typography="s1" color="text.tertiary" sx={{ my: -0.5 }}>
        {emptyText}
      </Typography>
    )}
  </Section>
);

PersonaInfoPanel.propTypes = {
  title: PropTypes.string.isRequired,
  rows: PropTypes.arrayOf(
    PropTypes.shape({
      label: PropTypes.string.isRequired,
      value: PropTypes.node,
    }),
  ).isRequired,
  emptyText: PropTypes.string,
  testId: PropTypes.string,
};

export default PersonaInfoPanel;
