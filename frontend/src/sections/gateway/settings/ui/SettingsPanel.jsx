import React, { useId } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";
import Section from "src/components/section";

// A titled section of a gateway settings page: the outlined panel the
// central Billing page uses for AI Gateway credits (radius 2, 16/24 px
// padding), a one-line description and at most a couple of actions.
// `flat` drops the panel for a section whose body is a table: tables sit on
// the page, never inside a card.
export default function SettingsPanel({
  title,
  description,
  actions,
  children,
  testId,
  flat = false,
  sx,
}) {
  const titleId = useId();
  return (
    <Section
      variant={flat ? "plain" : "panel"}
      component="section"
      aria-labelledby={titleId}
      data-testid={testId}
      sx={sx}
    >
      <Stack
        spacing={2}
        sx={{ p: flat ? 0 : { xs: 0.5, sm: 1.5 }, minWidth: 0 }}
      >
        <Stack
          direction={{ xs: "column", sm: "row" }}
          justifyContent="space-between"
          alignItems={{ xs: "flex-start", sm: "center" }}
          gap={1.5}
        >
          <Box sx={{ minWidth: 0 }}>
            <Typography id={titleId} component="h2" typography="m3">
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
  flat: PropTypes.bool,
  sx: PropTypes.object,
};
