import PropTypes from "prop-types";
import { Children } from "react";
import { Box, Stack, Typography } from "@mui/material";

export default function SectionCard({
  title,
  subtitle,
  action,
  children,
  sx,
  dense,
  wrap,
  roomy,
  id,
}) {
  // A header with nothing under it would draw its line on the card's own border.
  const hasBody = Children.toArray(children).length > 0;
  return (
    <Box
      id={id}
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        bgcolor: "background.paper",
        overflow: "hidden",
        ...sx,
      }}
    >
      {(title || action) && (
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          spacing={wrap ? 0 : 2}
          sx={{
            ...(wrap && { flexWrap: "wrap", columnGap: 2, rowGap: 1.25 }),
            px: roomy ? 2.5 : 1.5,
            py: roomy ? 1.75 : dense ? 0.5 : 0.75,
            minHeight: roomy ? 0 : 36,
            ...(hasBody && {
              borderBottom: "1px solid",
              borderColor: "divider",
            }),
          }}
        >
          <Box minWidth={wrap ? "auto" : 0}>
            {/*
              component="div" so callers can pass a React element (a
              picker, a chip row, a compound layout) as title without
              producing invalid DOM — a div child inside a <p> triggers
              a browser auto-close and a hydration warning.
            */}
            <Typography
              component="div"
              sx={{
                typography: roomy ? "s1" : "s1_2",
                fontWeight: roomy ? 600 : 500,
              }}
            >
              {title}
            </Typography>
            {subtitle && (
              <Typography
                component="div"
                sx={{ typography: roomy ? "s2" : "s3", color: "text.subtitle" }}
              >
                {subtitle}
              </Typography>
            )}
          </Box>
          {action}
        </Stack>
      )}
      {children}
    </Box>
  );
}
SectionCard.propTypes = {
  roomy: PropTypes.bool,
  title: PropTypes.node,
  subtitle: PropTypes.node,
  action: PropTypes.node,
  children: PropTypes.node,
  sx: PropTypes.object,
  dense: PropTypes.bool,
  wrap: PropTypes.bool,
  // A page anchor, e.g. to scroll the card into view.
  id: PropTypes.string,
};
