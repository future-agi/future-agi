import { useState } from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  Drawer,
  IconButton,
  Step,
  StepLabel,
  Stepper,
  Typography,
  useTheme,
} from "@mui/material";
import { Icon } from "@iconify/react";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import StepPlatformSelect from "./AddIntegrationWizard/StepPlatformSelect";
import StepCredentials from "./AddIntegrationWizard/StepCredentials";
import StepProjectMapping from "./AddIntegrationWizard/StepProjectMapping";
import StepSyncSettings from "./AddIntegrationWizard/StepSyncSettings";
import {
  DEFAULT_LANGFUSE_HOST,
  LANGFUSE_UNSUPPORTED_NOTICE,
  SKIP_PROJECT_MAPPING_PLATFORMS,
  SKIP_SYNC_SETTINGS_PLATFORMS,
} from "./constants";
import useLangfuseImportCapability from "./useLangfuseImportCapability";
import { coveredDrawerSx, useDrawerCovered } from "src/hooks/use-drawer-stack";

const FULL_STEPS = ["Platform", "Credentials", "Project", "Sync Settings"];
const SHORT_STEPS = ["Platform", "Credentials", "Sync Settings"];
const MINIMAL_STEPS = ["Platform", "Credentials"];

function WizardContent({
  onClose,
  initialPlatform,
  onSelectInstall,
  canConnect,
  langfuseImportSupported,
  langfuseImportLoading,
}) {
  const theme = useTheme();
  const navigate = useNavigate();
  const [activeStep, setActiveStep] = useState(initialPlatform ? 1 : 0);
  const [createdConnectionId, setCreatedConnectionId] = useState(null);
  const [createdConnection, setCreatedConnection] = useState(null);
  const [wizardData, setWizardData] = useState({
    platform: initialPlatform || "",
    hostUrl: DEFAULT_LANGFUSE_HOST,
    publicKey: "",
    secretKey: "",
    caCertificate: "",
    credentials: {},
    langfuseProjects: [],
    selectedLangfuseProject: null,
    totalTraces: 0,
    futureAgiProjectId: null,
    newProjectName: "",
    backfillOption: "new_only",
    backfillFromDate: null,
    backfillToDate: null,
    syncIntervalSeconds: 300,
  });

  const skipProjectMapping = SKIP_PROJECT_MAPPING_PLATFORMS.includes(
    wizardData.platform,
  );
  const skipSyncSettings = SKIP_SYNC_SETTINGS_PLATFORMS.includes(
    wizardData.platform,
  );
  const STEPS = skipSyncSettings
    ? MINIMAL_STEPS
    : skipProjectMapping
      ? SHORT_STEPS
      : FULL_STEPS;

  const handleNext = () => setActiveStep((prev) => prev + 1);
  const handleBack = () => setActiveStep((prev) => prev - 1);
  const updateData = (updates) =>
    setWizardData((prev) => ({ ...prev, ...updates }));

  const successStep = STEPS.length; // step after the last real step
  const handleSuccess = (connectionId, connection = null) => {
    setCreatedConnectionId(connectionId);
    setCreatedConnection(connection);
    setActiveStep(successStep);
  };

  const isSuccess = activeStep === successStep;
  // The connection is saved even when its initial sync could not be started;
  // it then comes back in the error state with a message (as on the detail page).
  const createdWithError = createdConnection?.status === "error";

  return (
    <Box
      display="flex"
      flexDirection="column"
      height="100%"
      sx={{
        p: theme.spacing(2),
        backgroundColor: theme.palette.background.paper,
      }}
    >
      {/* Header */}
      <Box
        display="flex"
        justifyContent="space-between"
        alignItems="center"
        mb={theme.spacing(2)}
      >
        <Typography fontSize={14} fontWeight={600}>
          {isSuccess ? "" : "Add Integration"}
        </Typography>
        <IconButton
          size="small"
          onClick={onClose}
          sx={{ color: "text.primary" }}
        >
          <Icon icon="solar:close-linear" />
        </IconButton>
      </Box>

      {/* Stepper */}
      {!isSuccess && (
        <Stepper activeStep={activeStep} sx={{ mb: theme.spacing(3) }}>
          {STEPS.map((label) => (
            <Step key={label}>
              <StepLabel>{label}</StepLabel>
            </Step>
          ))}
        </Stepper>
      )}

      {/* Step content — dynamic based on platform */}
      <Box sx={{ flex: 1, overflow: "auto" }}>
        {activeStep === 0 && (
          <StepPlatformSelect
            data={wizardData}
            onUpdate={updateData}
            onNext={handleNext}
            onSelectInstall={onSelectInstall}
            canConnect={canConnect}
            langfuseImportSupported={langfuseImportSupported}
            langfuseImportLoading={langfuseImportLoading}
          />
        )}
        {activeStep === 1 &&
          (wizardData.platform === "langfuse" &&
          !langfuseImportLoading &&
          langfuseImportSupported === false ? (
            <Box display="flex" flexDirection="column" gap={theme.spacing(2)}>
              <Alert severity="info" data-testid="langfuse-unsupported-notice">
                {LANGFUSE_UNSUPPORTED_NOTICE}
              </Alert>
              <Box>
                <Button size="small" variant="outlined" onClick={handleBack}>
                  Choose another platform
                </Button>
              </Box>
            </Box>
          ) : (
            <StepCredentials
              data={wizardData}
              onUpdate={updateData}
              onNext={handleNext}
              onBack={handleBack}
              onSuccess={skipSyncSettings ? handleSuccess : undefined}
            />
          ))}
        {!skipProjectMapping && activeStep === 2 && (
          <StepProjectMapping
            data={wizardData}
            onUpdate={updateData}
            onNext={handleNext}
            onBack={handleBack}
          />
        )}
        {!skipSyncSettings && activeStep === (skipProjectMapping ? 2 : 3) && (
          <StepSyncSettings
            data={wizardData}
            onUpdate={updateData}
            onBack={handleBack}
            onSuccess={handleSuccess}
          />
        )}
        {isSuccess && (
          <Box textAlign="center" py={theme.spacing(3)}>
            <Iconify
              icon="solar:check-circle-bold"
              width={64}
              sx={{ color: "success.main", mb: theme.spacing(2) }}
            />
            <Typography
              sx={{
                typography: "m3",
                fontWeight: "fontWeightSemiBold",
                color: "text.primary",
              }}
              gutterBottom
            >
              Integration Connected!
            </Typography>
            {createdWithError ? (
              <Alert
                severity="error"
                sx={{ mb: theme.spacing(3), textAlign: "left" }}
              >
                {createdConnection.status_message}
              </Alert>
            ) : (
              <Typography
                sx={{
                  typography: "s1",
                  color: "text.secondary",
                  mb: theme.spacing(3),
                }}
              >
                {skipSyncSettings
                  ? "Your integration is now active."
                  : "Your integration is now active. Traces will begin syncing shortly."}
              </Typography>
            )}
            <Box display="flex" justifyContent="center" gap={theme.spacing(2)}>
              {createdConnectionId && !skipSyncSettings && (
                <Button
                  variant="contained"
                  color="primary"
                  size="small"
                  onClick={() => {
                    onClose();
                    navigate(
                      paths.dashboard.settings.integrationDetail(
                        createdConnectionId,
                      ),
                    );
                  }}
                >
                  View Integration
                </Button>
              )}
              <Button
                variant={skipSyncSettings ? "contained" : "outlined"}
                color="primary"
                size="small"
                onClick={() => {
                  onClose();
                  if (skipSyncSettings) return; // just close the drawer
                  navigate(paths.dashboard.observe);
                }}
              >
                {skipSyncSettings ? "Done" : "Go to Project"}
              </Button>
            </Box>
          </Box>
        )}
      </Box>
    </Box>
  );
}

WizardContent.propTypes = {
  onClose: PropTypes.func.isRequired,
  initialPlatform: PropTypes.string,
  onSelectInstall: PropTypes.func.isRequired,
  canConnect: PropTypes.func,
  langfuseImportSupported: PropTypes.bool,
  langfuseImportLoading: PropTypes.bool,
};

export default function AddIntegrationWizard({
  open,
  onClose,
  initialPlatform,
  onSelectInstall,
  canConnect,
  langfuseImportSupported,
}) {
  const theme = useTheme();

  const covered = useDrawerCovered(open);
  const needsLangfuseCheck = Boolean(
    open &&
      typeof langfuseImportSupported !== "boolean" &&
      (!initialPlatform || initialPlatform === "langfuse"),
  );
  const probedLangfuse = useLangfuseImportCapability({
    enabled: needsLangfuseCheck,
  });
  const resolvedLangfuseImportSupported =
    typeof langfuseImportSupported === "boolean"
      ? langfuseImportSupported
      : probedLangfuse.supported;
  const resolvedLangfuseImportLoading =
    typeof langfuseImportSupported === "boolean"
      ? false
      : probedLangfuse.isLoading;

  return (
    <Drawer
      sx={coveredDrawerSx(covered)}
      anchor="right"
      open={open}
      onClose={onClose}
      SlideProps={{ unmountOnExit: true }}
      PaperProps={{
        sx: {
          height: "100vh",
          width: 480,
          position: "fixed",
          zIndex: 10,
          boxShadow: theme.customShadows?.drawer || "-10px 0px 100px #00000035",
          borderRadius: "0px !important",
          backgroundColor: "background.paper",
        },
      }}
      ModalProps={{
        BackdropProps: {
          style: {
            backgroundColor: "transparent",
            borderRadius: "0px !important",
          },
        },
      }}
    >
      <WizardContent
        onClose={onClose}
        initialPlatform={initialPlatform}
        onSelectInstall={onSelectInstall}
        canConnect={canConnect}
        langfuseImportSupported={resolvedLangfuseImportSupported}
        langfuseImportLoading={resolvedLangfuseImportLoading}
      />
    </Drawer>
  );
}

AddIntegrationWizard.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  initialPlatform: PropTypes.string,
  onSelectInstall: PropTypes.func.isRequired,
  // Whether the signed-in user may connect a platform, by its id.
  canConnect: PropTypes.func,
  langfuseImportSupported: PropTypes.bool,
};
