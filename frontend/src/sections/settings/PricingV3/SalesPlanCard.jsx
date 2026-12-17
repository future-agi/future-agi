import React from "react";
import PropTypes from "prop-types";
import { Box, Button, Chip, Typography } from "@mui/material";
import Section from "src/components/section";
import { ENTERPRISE_SALES_URL, contractFloorLabel } from "./salesPlan";

export default function SalesPlanCard({ tier, catalogPlan, isCurrent }) {
  const name = catalogPlan?.display_name || tier.display_name || tier.key;
  const floorLabel = contractFloorLabel(catalogPlan);

  return (
    <Section
      variant="panel"
      data-testid={`sales-plan-card-${tier.key}`}
      sx={{
        p: 3,
        flex: 1,
        position: "relative",
        borderColor: isCurrent ? "text.primary" : "divider",
      }}
    >
      {isCurrent && (
        <Chip
          label="Current"
          size="small"
          color="primary"
          sx={{ position: "absolute", top: 12, right: 12 }}
        />
      )}

      <Typography variant="h6" fontWeight={600} mb={0.5}>
        {name}
      </Typography>

      <Box mb={1.5}>
        <Typography variant="h5" fontWeight={600}>
          Custom
        </Typography>
        {floorLabel && (
          <Typography variant="caption" color="text.secondary" display="block">
            {floorLabel}
          </Typography>
        )}
      </Box>

      <Typography variant="body2" color="text.secondary" mb={2}>
        Custom limits, deployment options and support on an annual contract.
      </Typography>

      {isCurrent ? (
        <Button variant="outlined" fullWidth disabled>
          Current plan
        </Button>
      ) : (
        <Button
          variant="outlined"
          fullWidth
          component="a"
          href={ENTERPRISE_SALES_URL}
          target="_blank"
          rel="noopener noreferrer"
        >
          Talk to sales
        </Button>
      )}
    </Section>
  );
}

SalesPlanCard.propTypes = {
  tier: PropTypes.shape({
    key: PropTypes.string,
    display_name: PropTypes.string,
  }).isRequired,
  catalogPlan: PropTypes.object,
  isCurrent: PropTypes.bool,
};
