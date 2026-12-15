import PropTypes from "prop-types";
import { Box, Typography, useTheme } from "@mui/material";
import Section from "src/components/section";
import PlatformLogo from "../PlatformLogo";
import { INSTALL_FLOWS } from "../constants";
import useOfferedPlatforms from "../useOfferedPlatforms";

export default function StepPlatformSelect({ data, onUpdate, onNext, onSelectInstall }) {
  const theme = useTheme();
  const offeredPlatforms = useOfferedPlatforms();

  const handleSelect = (platformId) => {
    if (INSTALL_FLOWS[platformId]) {
      onSelectInstall(platformId);
      return;
    }
    onUpdate({ platform: platformId });
    onNext();
  };

  return (
    <Box display="flex" flexDirection="column" gap={theme.spacing(1.5)}>
      <Typography
        sx={{
          typography: "s1",
          color: "text.secondary",
          mb: theme.spacing(1),
        }}
      >
        Select the platform you want to connect
      </Typography>

      {offeredPlatforms.map((platform) => (
        <Section
          key={platform.id}
          variant="panel"
          onClick={() => handleSelect(platform.id)}
          sx={{
            borderColor:
              data.platform === platform.id ? "text.primary" : "divider",
            display: "flex",
            alignItems: "center",
            gap: theme.spacing(1.5),
          }}
        >
          <PlatformLogo platform={platform.id} size={28} />
          <Box flex={1}>
            <Box display="flex" alignItems="center" gap={theme.spacing(1)}>
              <Typography
                sx={{
                  typography: "s2_1",
                  fontWeight: "fontWeightSemiBold",
                  color: "text.primary",
                }}
              >
                {platform.name}
              </Typography>

            </Box>
            <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
              {platform.wizardDescription || platform.description}
            </Typography>
          </Box>
        </Section>
      ))}
    </Box>
  );
}

StepPlatformSelect.propTypes = {
  data: PropTypes.object.isRequired,
  onUpdate: PropTypes.func.isRequired,
  onNext: PropTypes.func.isRequired,
  onSelectInstall: PropTypes.func.isRequired,
};
