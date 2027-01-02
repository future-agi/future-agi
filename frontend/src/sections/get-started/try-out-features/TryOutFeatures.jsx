import { Box, Typography } from "@mui/material";
import PropTypes from "prop-types";
import React, { useMemo } from "react";
import { isOmegaConsoleEnabled } from "src/sections/omega/shell/flags";
import { PRODUCT_STATUS } from "src/sections/omega/shell/rollout";
import { useOmegaProducts } from "src/sections/omega/shell/useOmegaProducts";
import FeatureCard from "./FeatureCard";
import { featureCardList } from "../constant";
import ModelRoutes from "../ModelRoutes";

const TryOutFeatures = ({ onAddProviderKey, showModelRoutes = true }) => {
  const { statusOf } = useOmegaProducts();
  const consoleEnabled = isOmegaConsoleEnabled();

  const visibleCards = useMemo(
    () =>
      featureCardList.filter((item) => {
        if (!item.omegaProduct) {
          return true;
        }
        return (
          consoleEnabled &&
          statusOf(item.omegaProduct) === PRODUCT_STATUS.ADMITTED
        );
      }),
    [consoleEnabled, statusOf],
  );

  return (
    <Box>
      <Typography
        variant="m2"
        fontWeight={"fontWeightMedium"}
        color={"text.primary"}
      >
        Try out our features
      </Typography>
      {showModelRoutes && (
        <ModelRoutes
          sentence="Experiments and evaluations call a model, and your organization has no provider key of its own."
          onAddProviderKey={onAddProviderKey}
        />
      )}
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: {
            xs: "1fr",
            md: "repeat(3, minmax(0, 1fr))",
          },
          gap: 1.5,
          mt: 1.5,
        }}
      >
        {visibleCards.map((item) => (
          <FeatureCard
            key={item.title}
            title={item.title}
            description={item.description}
            imageUrl={item.image}
            imageUrlDark={item.imageDark}
            icon={item.icon}
            buttonTitle={item.buttonTitle}
            learnMoreLink={item.learnMoreLink}
            actionLink={item.actionLink}
          />
        ))}
      </Box>
    </Box>
  );
};

TryOutFeatures.propTypes = {
  onAddProviderKey: PropTypes.func,
  showModelRoutes: PropTypes.bool,
};

export default TryOutFeatures;
