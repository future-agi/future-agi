import PropTypes from "prop-types";
import { Alert, Box, Typography, useTheme } from "@mui/material";
import Section from "src/components/section";
import { endpoints } from "src/utils/axios";
import PlatformLogo from "../PlatformLogo";
import {
  INSTALL_FLOWS,
  isLangfuseImportSupported,
  LANGFUSE_UNSUPPORTED_NOTICE,
} from "../constants";
import useOfferedPlatforms from "../useOfferedPlatforms";

export default function StepPlatformSelect({
  data,
  onUpdate,
  onNext,
  onSelectInstall,
  langfuseImportSupported,
}) {
  const theme = useTheme();
  const offeredPlatforms = useOfferedPlatforms();
  const canImportLangfuse =
    langfuseImportSupported ??
    isLangfuseImportSupported(endpoints?.integrations);

  const handleSelect = (platformId) => {
    if (platformId === "langfuse" && !canImportLangfuse) {
      return;
    }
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

      {offeredPlatforms.map((platform) => {
        const isUnsupportedLangfuse =
          platform.id === "langfuse" && !canImportLangfuse;
        return (
          <Section
            key={platform.id}
            variant="panel"
            disabled={isUnsupportedLangfuse}
            onClick={
              isUnsupportedLangfuse
                ? undefined
                : () => handleSelect(platform.id)
            }
            sx={{
              borderColor:
                data.platform === platform.id ? "text.primary" : "divider",
              display: "flex",
              flexDirection: "column",
              gap: theme.spacing(1),
            }}
          >
            <Box display="flex" alignItems="center" gap={theme.spacing(1.5)}>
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
            </Box>
            {isUnsupportedLangfuse && (
              <Alert
                severity="info"
                data-testid="langfuse-unsupported-notice"
                sx={{ py: 0.5 }}
              >
                {LANGFUSE_UNSUPPORTED_NOTICE}
              </Alert>
            )}
          </Section>
        );
      })}
    </Box>
  );
}

StepPlatformSelect.propTypes = {
  data: PropTypes.object.isRequired,
  onUpdate: PropTypes.func.isRequired,
  onNext: PropTypes.func.isRequired,
  onSelectInstall: PropTypes.func.isRequired,
  langfuseImportSupported: PropTypes.bool,
};
