import React, { useId } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";
import Section from "src/components/section";

// A titled section of a gateway settings page: the outlined panel the
// central Billing page uses for AI Gateway credits (radius 2, 16/24 px
// padding), a one-line description and at most a couple of actions.
export default function SettingsPanel({
  title,
  description,
  actions,
  children,
  testId,
  sx,
}) {
  const titleId = useId();
  return (
    <Section
      variant="panel"
      component="section"
      aria-labelledby={titleId}
      data-testid={testId}
      sx={sx}
    >
      <Stack spacing={2} sx={{ p: { xs: 0.5, sm: 1.5 }, minWidth: 0 }}>
        <Stack
          direction={{ xs: "column", sm: "row" }}
          justifyContent="space-between"
          alignItems={{ xs: "flex-start", sm: "center" }}
          gap={1.5}
        >
          <Box sx={{ minWidth: 0 }}>
            <Typography
              id={titleId}
              component="h2"
              variant="subtitle1"
              fontWeight={600}
            >
              {title}
            </Typography>
            {description && (
              <Typography typography="s1" color="text.secondary">
                {description}
              </Typography>
            )}
          </Box>
          {actions && (
            <Stack direction="row" gap={1} flexWrap="wrap" flexShrink={0}>
              {actions}
            </Stack>
          )}
        </Stack>
        {children}
      </Stack>
    </Section>
  );
}

SettingsPanel.propTypes = {
  title: PropTypes.node.isRequired,
  description: PropTypes.node,
  actions: PropTypes.node,
  children: PropTypes.node,
  testId: PropTypes.string,
  sx: PropTypes.object,
};
