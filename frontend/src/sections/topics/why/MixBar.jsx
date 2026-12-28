import React from "react";
import PropTypes from "prop-types";
import { Box, Tooltip, Typography } from "@mui/material";
import { alpha, useTheme } from "@mui/material/styles";
import { formatPart } from "./whyApi";

// A number over every topic that moved with who was asking: one quiet bar
// split into the part new kinds of request carry ("New requests −2.5",
// hatched) and the part the requests already asked carry ("Same requests
// −1.9"), each as wide as its share of the move, labelled above. Its
// tooltip says it in full: "Different requests came in".

export default function MixBar({ model, unit = "", digits = 1 }) {
  const theme = useTheme();
  const parts = model?.parts ?? [];
  const total = parts.reduce((sum, part) => sum + Math.abs(part.value), 0);
  if (!parts.length || !total) return null;
  const hatch = alpha(theme.palette.text.tertiary, 0.32);
  const hatchGap = alpha(theme.palette.text.tertiary, 0.08);
  return (
    <Box
      role="group"
      aria-label="The change by kind of request"
      data-testid="why-mix-bar"
      sx={{ display: "flex", gap: "2px", mt: 1.5 }}
    >
      {parts.map((part) => {
        const amount = formatPart(part.value, unit, digits);
        return (
          <Tooltip
            key={part.key}
            title={`${part.label} ${amount}`}
            describeChild
            arrow
          >
            <Box
              tabIndex={0}
              role="img"
              data-testid="why-mix-part"
              data-part={part.key}
              data-share={(Math.abs(part.value) / total).toFixed(2)}
              aria-label={`${part.label} ${amount}`}
              sx={{
                display: "flex",
                flexDirection: "column",
                gap: 0.5,
                minWidth: 0,
                flex: `${Math.abs(part.value) / total} 1 0`,
                borderRadius: "4px",
                "&:focus-visible": {
                  outline: "2px solid",
                  outlineColor: "border.focus",
                },
              }}
            >
              <Typography variant="s1" noWrap sx={{ color: "text.secondary" }}>
                {`${part.short} `}
                <Box
                  component="span"
                  sx={{
                    color: "text.primary",
                    fontWeight: 600,
                    fontVariantNumeric: "tabular-nums",
                  }}
                >
                  {amount}
                </Box>
              </Typography>
              <Box
                sx={{
                  height: 8,
                  borderRadius: "2px",
                  background:
                    part.key === "new"
                      ? `repeating-linear-gradient(135deg, ${hatch} 0 1.5px, ${hatchGap} 1.5px 4.5px)`
                      : alpha(
                          part.worse === false
                            ? theme.palette.status.success.solid
                            : theme.palette.status.danger.solid,
                          0.22,
                        ),
                }}
              />
            </Box>
          </Tooltip>
        );
      })}
    </Box>
  );
}

MixBar.propTypes = {
  /** mixModel(result, worse). */
  model: PropTypes.shape({
    parts: PropTypes.arrayOf(
      PropTypes.shape({
        key: PropTypes.string.isRequired,
        label: PropTypes.string.isRequired,
        short: PropTypes.string.isRequired,
        value: PropTypes.number.isRequired,
        // The same requests' part: whether they went the worse way.
        worse: PropTypes.bool,
      }),
    ),
  }),
  /** The series' unit: "%" writes the parts in points. */
  unit: PropTypes.string,
  /** Decimals each part keeps, as the waterfall prints them. */
  digits: PropTypes.number,
};
