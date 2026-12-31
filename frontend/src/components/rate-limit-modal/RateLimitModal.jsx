import React, {
  Suspense,
  useEffect,
  useState,
  useRef,
  useCallback,
} from "react";
import {
  Alert,
  AlertTitle,
  Box,
  Button,
  IconButton,
  Slide,
  Typography,
} from "@mui/material";
import PropTypes from "prop-types";
import { closeSnackbar } from "notistack";
import Iconify from "../iconify";
import { useSocket } from "src/hooks/use-socket";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";
import { ShowComponent } from "../show";
import logger from "src/utils/logger";
import lazyWithRetry from "src/utils/lazyWithRetry";

// The pricing dialog loads the first time it is opened.
const PricingDialog = lazyWithRetry(() => import("./UpgradeNowModal"));

const RATE_LIMIT = "rate_limit_notification";

// The server sends the whole organization one rate limit message per refused
// call. A closed one stays closed until its messages have paused this long.
const RATE_LIMIT_PAUSE_MS = 10 * 60 * 1000;

const UploadLimitNotification = () => {
  const { socket } = useSocket();
  const { isCloud } = useDeploymentMode();
  const [showRateLimiter, setShowRateLimiter] = useState(false);
  const [alertData, setAlertData] = useState(null);
  const [dialogOpen, setDialogOpen] = useState(false);
  const [dialogMounted, setDialogMounted] = useState(false);

  // The rate limits this person closed: title -> when its last message came.
  // Other alerts answer what the person just did, so they always show.
  const closedRateLimits = useRef(new Map());
  const staysClosed = (data) => {
    const closed = closedRateLimits.current;
    const lastMessage = closed.get(data.alert_title);
    if (data.type !== RATE_LIMIT || lastMessage === undefined) return false;
    if (Date.now() - lastMessage > RATE_LIMIT_PAUSE_MS) {
      closed.delete(data.alert_title);
      return false;
    }
    closed.set(data.alert_title, Date.now());
    return true;
  };

  // Store message handler in a ref for proper cleanup
  const messageHandler = useRef((event) => {
    try {
      const data = JSON.parse(event.data);

      // Skip pong messages and filter for relevant notification types
      if (data?.type === "pong") return;

      // Only process rate limit or alert notifications
      if (data?.alert_title || data?.type === RATE_LIMIT) {
        if (window.location.pathname === "/auth/jwt/login") {
          setShowRateLimiter(false);
          return;
        }
        if (staysClosed(data)) return;

        if (showRateLimiter) {
          setShowRateLimiter(false);
        }

        setAlertData(data);

        // Small delay to ensure UI updates properly
        setTimeout(() => {
          // It may have been closed in the meantime.
          if (!staysClosed(data)) setShowRateLimiter(true);
        }, 500);
      }
    } catch (err) {
      logger.error("Error parsing WebSocket data:", err);
      setShowRateLimiter(false);
    }
  });

  // Handle WebSocket messages
  useEffect(() => {
    const messageHandlerValue = messageHandler.current;
    if (socket) {
      // Add event listener with the stored handler
      socket.addEventListener("message", messageHandlerValue);

      // Proper cleanup on component unmount or socket change
      return () => {
        if (socket) {
          socket.removeEventListener("message", messageHandlerValue);
        }
      };
    }
  }, [socket]);

  // Handle pathname changes (hide notification on login page)
  useEffect(() => {
    if (window.location.pathname === "/auth/jwt/login") {
      setShowRateLimiter(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [window.location.pathname]);

  // Fetch the pricing dialog while the notification is shown, so it opens
  // at once when the user clicks upgrade.
  useEffect(() => {
    if (showRateLimiter && isCloud) PricingDialog.preload();
  }, [showRateLimiter, isCloud]);

  const closeAlert = useCallback(() => {
    if (alertData?.type === RATE_LIMIT) {
      closedRateLimits.current.set(alertData.alert_title, Date.now());
    }
    setShowRateLimiter(false);
  }, [alertData]);

  const handleOpenDialog = useCallback(() => {
    setDialogMounted(true);
    setDialogOpen(true);
    closeAlert();
    closeSnackbar();
  }, [closeAlert]);

  const handleCloseDialog = useCallback(() => {
    setDialogOpen(false);
    setShowRateLimiter(false);
  }, []);

  return (
    <>
      <ShowComponent condition={showRateLimiter}>
        <Slide
          direction="left"
          in={showRateLimiter}
          mountOnEnter
          unmountOnExit
          timeout={300}
        >
          <Alert
            severity="error"
            icon={<Iconify icon="solar:danger-triangle-linear" />}
            sx={{
              "& .MuiAlert-message": {
                width: "100%",
              },
              width: "100%",
              height: "fit-content",
              minHeight: "100px",
              maxWidth: 510,
              padding: "16px",
              position: "fixed",
              bottom: "24px",
              right: "24px",
              zIndex: 9999,
              transition: "all 0.2s ease-in-out",
            }}
          >
            <AlertTitle sx={{ m: 0 }}>
              <Box
                sx={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "space-between",
                  mb: 0.5,
                }}
              >
                <Typography
                  variant="subtitle1"
                  sx={{
                    fontSize: "14px",
                    fontWeight: "600",
                    color: "text.primary",
                  }}
                >
                  {typeof alertData?.alert_title === "string"
                    ? alertData.alert_title
                    : "Notification"}
                </Typography>
                <IconButton
                  size="small"
                  aria-label="Close"
                  onClick={closeAlert}
                  sx={{
                    color: "text.primary",
                    "&:hover": {
                      backgroundColor: "action.hover",
                    },
                  }}
                >
                  <Iconify icon="solar:close-linear" />
                </IconButton>
              </Box>
            </AlertTitle>

            <Box sx={{ display: "flex", flexDirection: "column", gap: 0.5 }}>
              <Typography
                variant="body2"
                sx={{
                  fontSize: "11px",
                  fontWeight: "400",
                  color: "text.primary",
                }}
              >
                {typeof alertData?.alert_description === "string"
                  ? alertData.alert_description
                  : ""}
              </Typography>
              {/* Only Future AGI Cloud sells plans. */}
              {isCloud && (
                <Box sx={{ display: "flex", justifyContent: "flex-start" }}>
                  <Button
                    size="small"
                    variant="text"
                    onClick={handleOpenDialog}
                  >
                    Upgrade now
                  </Button>
                </Box>
              )}
            </Box>
          </Alert>
        </Slide>
      </ShowComponent>
      {dialogMounted && (
        <Suspense fallback={null}>
          <PricingDialog
            open={dialogOpen}
            onClose={handleCloseDialog}
            title={alertData?.subscription_title}
            description={alertData?.subscription_description}
          />
        </Suspense>
      )}
    </>
  );
};

UploadLimitNotification.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  alertData: PropTypes.object,
};

export default UploadLimitNotification;
