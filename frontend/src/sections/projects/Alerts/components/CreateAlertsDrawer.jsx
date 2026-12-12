import {
  Box,
  Button,
  Drawer,
  IconButton,
  Stack,
  Typography,
  useMediaQuery,
  useTheme,
  Link,
} from "@mui/material";
import PropTypes from "prop-types";
import React, {
  lazy,
  Suspense,
  useEffect,
  useLayoutEffect,
  useMemo,
  useState,
} from "react";
import SvgColor from "src/components/svg-color";
import AlertTabs from "./AlertTabs";
import { ShowComponent } from "src/components/show";
import { getDefaultDateRange } from "../common";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import { useAlertStore } from "../store/useAlertStore";
import {
  SelectAlertTypeSkeleton,
  AlertConfigFormSkeleton,
} from "./AlertSkeletons";
const SelectAlertType = lazy(() => import("./SelectAlertType"));
const AlertConfiguration = lazy(() => import("./AlertConfiguration"));
import { ConfirmDialog } from "src/components/custom-dialog";

// Space kept between a focused control and the edges of the step scrollport.
const FOCUS_GAP = 8;

// The visible box of a control: the outline of an input, the whole button.
const controlBox = (element) =>
  element.closest(".MuiInputBase-root, .MuiButtonBase-root") ?? element;

const tabs = [
  {
    title: "Select Alert Type",
  },
  {
    title: "Set Alert Configuration",
  },
];

export default function CreateAlertsDrawer({ open }) {
  const theme = useTheme();
  const phone = theme.breakpoints.down("sm");
  const isPhone = useMediaQuery(phone);
  const {
    alertType,
    mainPage,
    selectedProject,
    handleChangeAlertType,
    openSheetView,
    duplicateAlertName,
    currentTab,
    setCurrentTab,
    handleCloseCreateAlert,
    isConfirmationModalOpen,
    setConfirmationModalOpen,
  } = useAlertStore();
  const [dateFilter, setDateFilter] = useState(getDefaultDateRange());
  const [nextClicked, setNextClicked] = useState(false);
  const [footerContainer, setFooterContainer] = useState(null);
  // The step content scrolls in its own box between the header (on a phone,
  // with the chart controls strip) and the footer; the paper never scrolls,
  // so the actions are always on screen and never cover a focused field.
  const [scrollport, setScrollport] = useState(null);
  const [chartStrip, setChartStrip] = useState(null);

  // Every entry to Step 2, including a return from a scrolled Step 1, starts
  // at the top of the step and announces the step, without scrolling. Later
  // updates in the same step (lazy content, the graph, the form) don't.
  useLayoutEffect(() => {
    if (!isPhone || !scrollport || currentTab !== 1) return;
    scrollport.scrollTop = 0;
    scrollport.focus({ preventScroll: true });
  }, [isPhone, scrollport, currentTab]);

  // Scroll a control reached with Tab or Shift+Tab fully into the step
  // scrollport, with a small gutter.
  useEffect(() => {
    if (!isPhone || !scrollport) return undefined;
    // Pointer presses focus what they hit; moving it then would lose the
    // click, so only keyboard focus is corrected.
    let pointerFocus = false;
    const onPointerDown = () => {
      pointerFocus = true;
    };
    const onKeyDown = () => {
      pointerFocus = false;
    };
    const keepFocusInView = (event) => {
      const target = event.target;
      if (
        pointerFocus ||
        !(target instanceof Element) ||
        target === scrollport
      ) {
        return;
      }
      const box = controlBox(target).getBoundingClientRect();
      const { top, bottom } = scrollport.getBoundingClientRect();
      // The gap shrinks for tall controls so a fitting control still fits.
      const gap = Math.max(
        0,
        Math.min(FOCUS_GAP, (bottom - top - box.height) / 2),
      );
      if (box.top < top + gap || box.height > bottom - top) {
        scrollport.scrollTop -= top + gap - box.top;
      } else if (box.bottom > bottom - gap) {
        scrollport.scrollTop += box.bottom - (bottom - gap);
      }
    };
    scrollport.addEventListener("pointerdown", onPointerDown, true);
    scrollport.addEventListener("keydown", onKeyDown, true);
    scrollport.addEventListener("focusin", keepFocusInView);
    return () => {
      scrollport.removeEventListener("pointerdown", onPointerDown, true);
      scrollport.removeEventListener("keydown", onKeyDown, true);
      scrollport.removeEventListener("focusin", keepFocusInView);
    };
  }, [isPhone, scrollport]);

  const handleTrackEventAlertTypeSelected = () => {
    if (!alertType) return;
    trackEvent(Events.alertTypeClicked, {
      [PropertyName.type]: alertType,
    });
  };

  const handleChangeCurrentTab = (index) => {
    if (typeof index !== "number") {
      setCurrentTab(0);
      return;
    }

    if (index === 1 && !alertType) {
      return;
    }
    if (index === 1) {
      handleTrackEventAlertTypeSelected();
      setNextClicked(true);
    }
    setCurrentTab(index);
  };

  const handleNext = () => {
    setCurrentTab(1);
    setNextClicked(true);
    handleTrackEventAlertTypeSelected();
  };

  useEffect(() => {
    if (openSheetView) {
      setCurrentTab(1);
    }
  }, [openSheetView, setCurrentTab]);

  const completedSteps = useMemo(() => {
    if (openSheetView || nextClicked) {
      return [0];
    }

    return [];
  }, [nextClicked, openSheetView]);

  const handleConfirmClose = () => {
    handleCloseCreateAlert();
    setConfirmationModalOpen(false);
  };

  const alertOption = () => {
    return openSheetView
      ? duplicateAlertName
        ? "Duplicate "
        : "Edit "
      : "Create ";
  };

  const steps = (
    <>
      <ShowComponent condition={currentTab === 0}>
        <Suspense fallback={<SelectAlertTypeSkeleton />}>
          <SelectAlertType
            alertType={alertType}
            onChange={handleChangeAlertType}
            onCancel={() => setConfirmationModalOpen(true)}
            handleNext={handleNext}
            footerContainer={footerContainer}
          />
        </Suspense>
      </ShowComponent>
      <ShowComponent condition={currentTab === 1}>
        <Suspense fallback={<AlertConfigFormSkeleton />}>
          <AlertConfiguration
            dateFilter={dateFilter}
            setDateFilter={setDateFilter}
            footerContainer={footerContainer}
            chartControlsContainer={isPhone ? chartStrip : null}
          />
        </Suspense>
      </ShowComponent>
    </>
  );

  return (
    <>
      <Drawer
        anchor={"bottom"}
        open={open}
        onClose={() => setConfirmationModalOpen(true)}
        PaperProps={{
          sx: {
            height: "100vh",
            maxHeight: "100vh",
            // A fixed, non-scrolling paper; only the step scrollport inside
            // it scrolls, and the footer stays below it.
            overflow: "hidden",
            display: "flex",
            flexDirection: "column",
            borderRadius: "0 !important",
            padding: theme.spacing(0, 2.5),
            [phone]: {
              height: "100dvh",
              maxHeight: "100dvh",
              // 16px gutters on a phone.
              px: "16px",
            },
          },
        }}
        SlideProps={{
          onExited: () => {
            setNextClicked(false);
          },
        }}
        ModalProps={{
          hideBackdrop: true,
        }}
      >
        <Box
          sx={{
            display: "flex",
            flexDirection: "column",
            gap: 2,
            flex: 1,
            minHeight: 0,
            minWidth: 0,
            [phone]: { gap: "8px" },
          }}
        >
          <Stack
            gap={2}
            sx={{
              backgroundColor: "background.paper",
              flexShrink: 0,
              paddingTop: theme.spacing(2),
              [phone]: { position: "static" },
            }}
          >
            <Stack
              flexDirection={"row"}
              justifyContent={"space-between"}
              alignItems={"center"}
            >
              <Box
                display="flex"
                alignItems="center"
                justifyContent="space-between"
                width="97%"
              >
                <Typography
                  variant="m3"
                  color={"text.primary"}
                  fontWeight={"fontWeightSemiBold"}
                >
                  {alertOption()}
                  alert
                </Typography>
                <Link
                  href="https://docs.futureagi.com/docs/observe/features/alerts"
                  underline="always"
                  color="text.link"
                  target="_blank"
                  rel="noopener noreferrer"
                  fontWeight="fontWeightMedium"
                >
                  Learn more
                </Link>
              </Box>
              <IconButton
                size="small"
                onClick={() => setConfirmationModalOpen(true)}
                sx={{
                  margin: 0,
                }}
              >
                <SvgColor
                  sx={{
                    color: "text.primary",
                    height: theme.spacing(3),
                    width: theme.spacing(3),
                  }}
                  src="/assets/icons/ic_close.svg"
                />
              </IconButton>
            </Stack>
            {isPhone && mainPage && selectedProject && !openSheetView && (
              <Stack
                direction="row"
                justifyContent="space-between"
                alignItems="center"
                gap={1}
              >
                <Typography
                  component="h2"
                  variant="s1"
                  fontWeight="fontWeightSemiBold"
                >
                  Choose a project
                </Typography>
                <Typography variant="s3" color="text.secondary">
                  Completed
                </Typography>
              </Stack>
            )}
            <AlertTabs
              tabs={tabs}
              currentTab={currentTab}
              completedIndexes={completedSteps}
              onChange={handleChangeCurrentTab}
            />
          </Stack>
          {isPhone && (
            // Step 2's chart controls, outside the plot and the step
            // scrollport, so resizing the plot never moves them. A divider
            // closes the strip, so date ranges scrolled up pass under a
            // visible edge and never read as covered by it.
            <Box
              ref={setChartStrip}
              data-alert-chart-strip=""
              sx={{
                display: "flex",
                flexWrap: "wrap",
                alignItems: "center",
                gap: "8px",
                flexShrink: 0,
                minWidth: 0,
                pb: "8px",
                borderBottom: 1,
                borderColor: "divider",
                bgcolor: "background.paper",
                "&:empty": { display: "none" },
              }}
            />
          )}
          <Box
            ref={setScrollport}
            role="region"
            aria-label={tabs[currentTab]?.title}
            tabIndex={-1}
            data-alert-step-scrollport=""
            sx={{
              flex: 1,
              minHeight: 0,
              minWidth: 0,
              overflowY: "auto",
              overflowX: "auto",
              overscrollBehavior: "contain",
              scrollPaddingTop: `${FOCUS_GAP}px`,
              scrollPaddingBottom: `${FOCUS_GAP}px`,
              outline: "none",
              [phone]: { overflowX: "hidden" },
            }}
          >
            {steps}
          </Box>
          {/* The actions stay in flow below the step scrollport, with the
              safe area below them. */}
          <Box
            component="footer"
            ref={setFooterContainer}
            sx={{
              flexShrink: 0,
              bgcolor: "background.paper",
              borderTop: 1,
              borderColor: "divider",
              pt: 2,
              pb: `calc(${theme.spacing(2)} + env(safe-area-inset-bottom, 0px))`,
              [phone]: { pt: 1 },
            }}
          />
        </Box>
      </Drawer>
      <ConfirmDialog
        content="Are you sure you want to close? Your work will be lost"
        action={
          <Button
            variant="contained"
            color="error"
            size="small"
            onClick={handleConfirmClose}
          >
            Confirm
          </Button>
        }
        open={isConfirmationModalOpen}
        onClose={() => setConfirmationModalOpen(false)}
        title="Confirm Action"
        message="Are you sure you want to proceed?"
      />
    </>
  );
}

CreateAlertsDrawer.displayName = "CreateAlertsDrawer";

CreateAlertsDrawer.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
};
