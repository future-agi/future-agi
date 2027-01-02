import { Box, Button, CircularProgress, Stack, Typography } from "@mui/material";
import React, { useEffect, useState } from "react";
import { useNavigate } from "react-router";
import PropTypes from "prop-types";
import HeaderContent from "./HeaderContent";
import VideoContent from "./VideoContent";
import GetStartedDemoVideo from "../../GetStartedDemoVideo";
import { getNextStepLabel, setupObserveVideoContent } from "../../constant";
import NewObserve from "src/sections/project/NewProject/NewObserve";
import CreateApiKey from "src/sections/keys/view/CreateApiKey";
import { canManageKeys } from "src/sections/keys/view/keyAccess";
import { useAuthContext } from "src/auth/hooks";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { handleOnDocsClicked } from "src/utils/Mixpanel";
import { trackPostHogEvent } from "src/utils/PostHog/posthog";

export const OBSERVE_POLL_INTERVAL_MS = 10_000;
export const OBSERVE_POLL_MAX_DURATION_MS = 10 * 60 * 1000;

const SetupObsabilityInApplication = ({
  setCurrentLabel,
  observeCompleted = false,
  refetchChecks,
}) => {
  const navigate = useNavigate();
  const { user } = useAuthContext();
  const { currentWorkspaceRole } = useWorkspace();
  const [showDemoModal, setShowDemoModal] = useState(false);
  const [createKeyOpen, setCreateKeyOpen] = useState(false);
  const [pollExpired, setPollExpired] = useState(false);

  const canCreateKey = canManageKeys(
    user?.organization_role,
    currentWorkspaceRole || user?.default_workspace_role,
  );

  const {
    title,
    description,
    srcThumbnail,
    buttonTitle,
    linkTitle,
    viewDocLink,
    iframeVideo,
  } = setupObserveVideoContent;

  // Poll first-checks every 10s while waiting for the first trace,
  // stopping when observe becomes true, when the tab is hidden, or after 10 min.
  useEffect(() => {
    if (observeCompleted || typeof refetchChecks !== "function") {
      setPollExpired(false);
      return undefined;
    }

    const startedAt = Date.now();
    let intervalId = null;

    const stopInterval = () => {
      if (intervalId !== null) {
        clearInterval(intervalId);
        intervalId = null;
      }
    };

    const startInterval = () => {
      if (intervalId !== null) return;
      if (typeof document !== "undefined" && document.hidden) return;
      if (Date.now() - startedAt >= OBSERVE_POLL_MAX_DURATION_MS) {
        setPollExpired(true);
        return;
      }
      intervalId = setInterval(() => {
        if (typeof document !== "undefined" && document.hidden) {
          stopInterval();
          return;
        }
        if (Date.now() - startedAt >= OBSERVE_POLL_MAX_DURATION_MS) {
          stopInterval();
          setPollExpired(true);
          return;
        }
        refetchChecks();
      }, OBSERVE_POLL_INTERVAL_MS);
    };

    const handleVisibilityChange = () => {
      if (typeof document !== "undefined" && document.hidden) {
        stopInterval();
      } else {
        startInterval();
      }
    };

    startInterval();
    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", handleVisibilityChange);
    }

    return () => {
      stopInterval();
      if (typeof document !== "undefined") {
        document.removeEventListener(
          "visibilitychange",
          handleVisibilityChange,
        );
      }
    };
  }, [observeCompleted, refetchChecks]);

  const handleClose = () => {
    setShowDemoModal(false);
  };

  const handleSkip = () => {
    trackPostHogEvent("get_started_cta_clicked", {
      step: "observe",
      cta: "skip",
    });
    setCurrentLabel(getNextStepLabel("SetupObsabilityInApplication"));
  };

  return (
    <Box sx={{ width: "100%" }}>
      <Box
        sx={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "flex-start",
          gap: 2,
        }}
      >
        <HeaderContent
          title="Connect your app"
          description="Send your first trace in about 5 minutes. No model keys or upgrade needed."
        />
        <Button
          variant="text"
          size="small"
          sx={{ color: "text.secondary" }}
          onClick={handleSkip}
        >
          Skip
        </Button>
      </Box>

      <Box sx={{ height: "330px", overflowY: "auto", mt: 2 }}>
        <Stack spacing={2}>
          {/* Step 1: Create Future AGI API key inline */}
          <Box
            sx={{
              p: 1.5,
              borderRadius: 1,
              border: 1,
              borderColor: "divider",
              bgcolor: "background.neutral",
            }}
          >
            <Stack
              direction={{ xs: "column", sm: "row" }}
              spacing={1.5}
              alignItems={{ xs: "flex-start", sm: "center" }}
              justifyContent="space-between"
            >
              <Box>
                <Typography
                  variant="s1"
                  fontWeight="fontWeightMedium"
                  color="text.primary"
                >
                  1. Create your API key
                </Typography>
                <Typography
                  variant="s2"
                  color="text.secondary"
                  sx={{ display: "block", mt: 0.25 }}
                >
                  {canCreateKey
                    ? "You'll paste this key into the code below. Keep it secret."
                    : "Ask an admin for an API key."}
                </Typography>
              </Box>
              {canCreateKey && (
                <Button
                  variant="contained"
                  color="primary"
                  size="small"
                  onClick={() => {
                    trackPostHogEvent("get_started_cta_clicked", {
                      step: "observe",
                      cta: "create_api_key",
                    });
                    setCreateKeyOpen(true);
                  }}
                >
                  Create API key
                </Button>
              )}
            </Stack>
          </Box>

          {/* Step 2: Install and send a trace */}
          <Box>
            <Typography
              variant="s1"
              fontWeight="fontWeightMedium"
              color="text.primary"
              sx={{ mb: 1 }}
            >
              2. Install and send a trace
            </Typography>
            <VideoContent
              title={title}
              description={description}
              srcThumbnail={srcThumbnail}
              buttonTitle={buttonTitle}
              linkTitle={linkTitle}
              viewDocLink={viewDocLink}
              checkNowAction={() => setShowDemoModal(true)}
              onViewDocsLinkClick={() =>
                handleOnDocsClicked("get_started_observe")
              }
            />
            <NewObserve
              showPlaceholderHint
              showApiKeyActions={false}
              onSnippetCopy={() =>
                trackPostHogEvent("get_started_cta_clicked", {
                  step: "observe",
                  cta: "copy_snippet",
                })
              }
            />
          </Box>

          {/* Step 3: Live first-trace status */}
          <Box
            sx={{
              p: 1.5,
              borderRadius: 1,
              border: 1,
              borderColor: observeCompleted ? "status.success.border" : "divider",
              bgcolor: observeCompleted
                ? "status.success.bg"
                : "background.neutral",
            }}
          >
            {observeCompleted ? (
              <Stack
                direction={{ xs: "column", sm: "row" }}
                spacing={1.5}
                alignItems={{ xs: "flex-start", sm: "center" }}
                justifyContent="space-between"
              >
                <Typography
                  variant="s1"
                  fontWeight="fontWeightMedium"
                  color="status.success.fg"
                >
                  First trace received
                </Typography>
                <Button
                  variant="contained"
                  color="primary"
                  size="small"
                  onClick={() => {
                    trackPostHogEvent("get_started_cta_clicked", {
                      step: "observe",
                      cta: "view_trace",
                    });
                    navigate("/dashboard/observe");
                  }}
                >
                  View your trace
                </Button>
              </Stack>
            ) : (
              <Stack direction="row" spacing={1.25} alignItems="center">
                {!pollExpired && <CircularProgress size={16} />}
                <Typography variant="s2" color="text.secondary">
                  {pollExpired
                    ? "Still waiting for your first trace. Run your snippet and refresh to check again."
                    : "Waiting for your first trace…"}
                </Typography>
              </Stack>
            )}
          </Box>
        </Stack>
      </Box>

      <CreateApiKey
        open={createKeyOpen}
        onClose={() => setCreateKeyOpen(false)}
        source="get_started"
      />

      <GetStartedDemoVideo
        showDemoModal={showDemoModal}
        handleClose={handleClose}
        headingTitle="Demo"
        viewDockAction={() => {
          window.open(viewDocLink);
          handleOnDocsClicked("get_started_observe_demo_modal");
        }}
        viewDocTitle="View docs"
        buttonTitle="Start observing"
        buttonAction={handleClose}
        videoComponent={
          <div
            style={{
              position: "relative",
              paddingBottom: "calc(53.0625% + 41px)",
              height: 0,
              width: "100%",
            }}
          >
            <iframe
              src={iframeVideo}
              title="Observe: Future AGI"
              frameBorder="0"
              loading="lazy"
              allow="clipboard-write"
              allowFullScreen
              style={{
                position: "absolute",
                top: 0,
                left: 0,
                width: "100%",
                height: "100%",
                colorScheme: "light",
              }}
            />
          </div>
        }
      />
    </Box>
  );
};

export default SetupObsabilityInApplication;

SetupObsabilityInApplication.propTypes = {
  setCurrentLabel: PropTypes.func,
  observeCompleted: PropTypes.bool,
  refetchChecks: PropTypes.func,
};
