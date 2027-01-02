import PropTypes from "prop-types";
import { Alert, Box, Typography, useTheme } from "@mui/material";
import Section from "src/components/section";
import { useErrorFeedSettings } from "src/hooks/useErrorFeedSettings";
import IntegrationAdminOnly from "../IntegrationAdminOnly";
import PlatformLogo from "../PlatformLogo";
import { INSTALL_FLOWS, LANGFUSE_UNSUPPORTED_NOTICE } from "../constants";
import useLangfuseImportCapability from "../useLangfuseImportCapability";
import useOfferedPlatforms from "../useOfferedPlatforms";

export default function StepPlatformSelect({
  data,
  onUpdate,
  onNext,
  onSelectInstall,
  canConnect = () => true,
  langfuseImportSupported,
  langfuseImportLoading,
}) {
  const theme = useTheme();
  const offeredPlatforms = useOfferedPlatforms();
  const { lockReason: slackLockReason } = useErrorFeedSettings();
  const hasExplicitCapability = typeof langfuseImportSupported === "boolean";
  const probedLangfuse = useLangfuseImportCapability({
    enabled: !hasExplicitCapability,
  });
  const isCheckingLangfuse = hasExplicitCapability
    ? Boolean(langfuseImportLoading)
    : probedLangfuse.isLoading;
  const canImportLangfuse = hasExplicitCapability
    ? langfuseImportSupported
    : probedLangfuse.supported;

  const handleSelect = (platformId) => {
    if (platformId === "slack" && slackLockReason) return;
    if (platformId === "langfuse" && (isCheckingLangfuse || !canImportLangfuse)) {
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
          platform.id === "langfuse" &&
          !isCheckingLangfuse &&
          !canImportLangfuse;
        const isLangfuseDisabled =
          platform.id === "langfuse" &&
          (isCheckingLangfuse || !canImportLangfuse);
        // As on the page's own tiles: GitHub takes the organization's Owner or
        // Admin, whom a workspace Admin who opened this window need not be.
        const allowed = canConnect(platform.id);
        const lockReason = platform.id === "slack" && slackLockReason;
        return (
          <IntegrationAdminOnly key={platform.id} block allowed={allowed}>
            <Section
              variant="panel"
              disabled={isLangfuseDisabled || !allowed || !!lockReason}
              onClick={
                isLangfuseDisabled ? undefined : () => handleSelect(platform.id)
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
                  <Box
                    display="flex"
                    alignItems="center"
                    gap={theme.spacing(1)}
                  >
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
                    {lockReason ||
                      platform.wizardDescription ||
                      platform.description}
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
          </IntegrationAdminOnly>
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
  canConnect: PropTypes.func,
  langfuseImportSupported: PropTypes.bool,
  langfuseImportLoading: PropTypes.bool,
};
