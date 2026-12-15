import {
  Box,
  IconButton,
  Typography,
  useMediaQuery,
  useTheme,
} from "@mui/material";
import React, { useCallback, useEffect, useId, useRef, useState } from "react";
import { createPortal } from "react-dom";
import ReactApexChart from "react-apexcharts";
import Iconify from "src/components/iconify";
import SvgColor from "src/components/svg-color";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import PropTypes from "prop-types";

const EXPANDED_HEIGHT = 300;
// Leave room for the axes and the Apex legend even at the smallest setting.
const MIN_PHONE_HEIGHT = 180;
// A short phone (such as 390x600) starts the wizard chart lower.
const SHORT_PHONE_HEIGHT = 200;
const SHORT_PHONE = "(max-width:599.95px) and (max-height:700px)";
// The resize controls use text.secondary icons and a border.bright outline so
// both read at 3:1 or better on the paper surface in light and dark.
// In the wizard strip both controls are whole 44px targets side by side.
const STRIP_TARGET = {
  position: "static",
  width: 44,
  height: 44,
  flexShrink: 0,
};
const clampPhoneHeight = (height) =>
  Math.min(EXPANDED_HEIGHT, Math.max(MIN_PHONE_HEIGHT, Math.round(height)));

// Pass controlsContainer (the Create Alerts wizard) to render the phone
// resize controls there, outside the plot, so a growing plot never moves or
// hides them. Without it the chart is unchanged.
export default function AlertsChart({ series, options, controlsContainer }) {
  // null is the starting height, which a collapsed chart reopens at.
  const [height, setHeight] = useState(null);
  const [isDragging, setIsDragging] = useState(false);
  const boxRef = useRef(null);
  const phoneDragRef = useRef(null);
  const plotId = useId();
  const theme = useTheme();
  const phone = theme.breakpoints.down("sm");
  const isPhone = useMediaQuery(phone);
  const isShortPhone = useMediaQuery(SHORT_PHONE);
  const inStrip = Boolean(controlsContainer) && isPhone;
  const initialHeight =
    inStrip && isShortPhone ? SHORT_PHONE_HEIGHT : EXPANDED_HEIGHT;
  const currentHeight = height ?? initialHeight;
  const phoneHeight = currentHeight === 0 ? 0 : clampPhoneHeight(currentHeight);
  const hasPhoneGrip = isPhone && phoneHeight > 0;
  const heightTransition = isDragging ? "none" : "height 400ms ease-in-out";

  const handleMouseMove = useCallback(
    (e) => {
      if (isDragging) {
        const rect = boxRef.current.getBoundingClientRect();
        let newHeight = e.clientY - rect.y;
        newHeight = Math.max(0, newHeight);
        newHeight = Math.round(newHeight);
        if (newHeight > EXPANDED_HEIGHT) return;
        setHeight(newHeight);
      }
    },
    [isDragging],
  );

  const handleMouseDown = () => {
    setIsDragging(true);
  };

  const toggleHeight = () => {
    setHeight(currentHeight > 0 ? 0 : null);
  };

  const handleMouseUp = () => {
    setIsDragging(false);
  };

  const handleGripPointerDown = (event) => {
    if (event.button !== 0 || phoneDragRef.current) return;
    event.currentTarget.setPointerCapture(event.pointerId);
    phoneDragRef.current = {
      id: event.pointerId,
      y: event.clientY,
      height: phoneHeight,
    };
    setIsDragging(true);
  };

  const handleGripPointerMove = (event) => {
    const drag = phoneDragRef.current;
    if (!drag || drag.id !== event.pointerId) return;
    setHeight(clampPhoneHeight(drag.height + event.clientY - drag.y));
  };

  const handleGripPointerEnd = (event) => {
    if (phoneDragRef.current?.id !== event.pointerId) return;
    phoneDragRef.current = null;
    setIsDragging(false);
    if (event.currentTarget.hasPointerCapture?.(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
  };

  const handleGripKeyDown = (event) => {
    const nextHeight = {
      ArrowDown: phoneHeight - 10,
      ArrowLeft: phoneHeight - 10,
      ArrowUp: phoneHeight + 10,
      ArrowRight: phoneHeight + 10,
      Home: MIN_PHONE_HEIGHT,
      End: EXPANDED_HEIGHT,
    }[event.key];
    if (typeof nextHeight !== "number") return;
    event.preventDefault();
    setHeight(clampPhoneHeight(nextHeight));
  };

  useEffect(() => {
    if (isDragging && !isPhone) {
      window.addEventListener("mousemove", handleMouseMove);
      window.addEventListener("mouseup", handleMouseUp);
    } else {
      window.removeEventListener("mousemove", handleMouseMove);
      window.removeEventListener("mouseup", handleMouseUp);
    }

    return () => {
      window.removeEventListener("mousemove", handleMouseMove);
      window.removeEventListener("mouseup", handleMouseUp);
    };
  }, [handleMouseMove, isDragging, isPhone]);

  // The tooltips repeat each control's name; in the phone strip a visible
  // caption names them too, since touch has no hover.
  const controls = (
    <>
      <CustomTooltip show title="Toggle chart height" arrow>
        <IconButton
          size="small"
          aria-label="Toggle chart height"
          aria-expanded={isPhone ? phoneHeight > 0 : undefined}
          aria-controls={inStrip ? plotId : undefined}
          sx={{
            position: "absolute",
            bottom: "-12px",
            [phone]: { bottom: 0 },
            left: "30px",
            zIndex: 10,
            ...(inStrip && STRIP_TARGET),
            border: "1px solid",
            borderColor: "border.bright",
            backgroundColor: "background.paper",
          }}
          onClick={toggleHeight}
        >
          <Iconify
            icon="solar:chevrons-down-up-linear"
            width={16}
            sx={{ color: "text.secondary" }}
          />
        </IconButton>
      </CustomTooltip>
      <CustomTooltip show title="Chart height" arrow disableTouchListener>
        <Box
          role={hasPhoneGrip ? "slider" : undefined}
          tabIndex={hasPhoneGrip ? 0 : undefined}
          aria-label={hasPhoneGrip ? "Chart height" : undefined}
          aria-orientation={hasPhoneGrip ? "vertical" : undefined}
          aria-valuemin={hasPhoneGrip ? MIN_PHONE_HEIGHT : undefined}
          aria-valuemax={hasPhoneGrip ? EXPANDED_HEIGHT : undefined}
          aria-valuenow={hasPhoneGrip ? phoneHeight : undefined}
          aria-valuetext={hasPhoneGrip ? `${phoneHeight} pixels` : undefined}
          sx={{
            position: "absolute",
            bottom: "-12px",
            [phone]: {
              bottom: 0,
              width: inStrip ? 44 : 32,
              height: inStrip ? 44 : 32,
              display: phoneHeight === 0 ? "none" : "flex",
              touchAction: "none",
              userSelect: "none",
              "&:focus-visible": {
                outline: "2px solid",
                outlineColor: "primary.main",
              },
            },
            left: "70px",
            ...(inStrip && STRIP_TARGET),
            borderRadius: "50%",
            zIndex: 10,
            display: "flex",
            justifyContent: "center",
            alignItems: "center",
            border: "1px solid",
            borderColor: "border.bright",
            padding: 0.3,
            backgroundColor: isDragging
              ? "background.neutral"
              : "background.paper",
            cursor: isDragging ? "grabbing" : "grab",
          }}
          onMouseDown={isPhone ? undefined : handleMouseDown}
          onPointerDown={hasPhoneGrip ? handleGripPointerDown : undefined}
          onPointerMove={hasPhoneGrip ? handleGripPointerMove : undefined}
          onPointerUp={inStrip ? handleGripPointerEnd : undefined}
          onPointerCancel={inStrip ? handleGripPointerEnd : undefined}
          onLostPointerCapture={isPhone ? handleGripPointerEnd : undefined}
          onKeyDown={hasPhoneGrip ? handleGripKeyDown : undefined}
        >
          <Iconify
            icon="solar:grip-horizontal-linear"
            width={16}
            sx={{ color: "text.secondary", padding: theme.spacing(0.25) }}
          />
        </Box>
      </CustomTooltip>
      {inStrip && (
        <Typography
          aria-hidden="true"
          variant="s3"
          fontWeight={"fontWeightRegular"}
          color={"text.secondary"}
        >
          Chart height
        </Typography>
      )}
    </>
  );

  return (
    <Box
      sx={{
        height: `${currentHeight}px`,
        position: "relative",
        transition: heightTransition,
        [phone]: {
          height: "auto",
          minWidth: 0,
          pb: inStrip ? 0 : 4,
          "& > .alert-chart-plot": {
            height: `${phoneHeight}px`,
            // Apex sets an inline min-height that otherwise holds the plot
            // open even when the visible chart height is zero.
            minHeight: "0 !important",
            overflow: "hidden",
            visibility: phoneHeight === 0 ? "hidden" : undefined,
            transition: heightTransition,
          },
          "& .apexcharts-legend-series": { maxWidth: "100%" },
          "& .apexcharts-legend-text": { overflowWrap: "anywhere" },
        },
      }}
      onMouseMove={isPhone ? undefined : handleMouseMove}
      ref={boxRef}
      className="alert-chart-wrapper"
    >
      <ReactApexChart
        // Apex merges options on update; crossing sm must restore defaults.
        key={isPhone ? "phone" : "wide"}
        className="alert-chart-plot"
        id={plotId}
        options={
          isPhone
            ? {
                ...options,
                legend: {
                  ...options?.legend,
                  position: "bottom",
                  horizontalAlign: "left",
                },
              }
            : options
        }
        series={series}
        type="line"
        height={hasPhoneGrip ? phoneHeight : EXPANDED_HEIGHT}
      />

      <Box
        display="flex"
        flexDirection="column"
        gap={1}
        sx={{
          position: "absolute",
          top: 2,
          right: 0,
          flexDirection: "row",
          display: currentHeight === 0 ? "none" : "flex",
          [phone]: { position: "static", flexWrap: "wrap", mt: 1 },
        }}
      >
        <Box display="flex" alignItems="center" gap={1}>
          <SvgColor
            src="/assets/icons/status/success.svg"
            sx={{
              height: 16,
              width: 16,
              bgcolor: "status.success.solid",
            }}
          />
          <Typography
            variant="s3"
            fontWeight={"fontWeightRegular"}
            color={"text.primary"}
          >
            Healthy
          </Typography>
        </Box>
        <Box display="flex" alignItems="center" gap={1}>
          <SvgColor
            src="/assets/icons/ic_critical.svg"
            sx={{
              height: 16,
              width: 16,
              bgcolor: "status.danger.solid",
            }}
          />
          <Typography
            variant="s3"
            fontWeight={"fontWeightRegular"}
            color={"text.primary"}
          >
            Critical
          </Typography>
        </Box>
        <Box display="flex" alignItems="center" gap={1}>
          <SvgColor
            src="/assets/icons/ic_warning.svg"
            sx={{
              height: 16,
              width: 16,
              bgcolor: "status.warning.solid",
            }}
          />
          <Typography
            variant="s3"
            fontWeight={"fontWeightRegular"}
            color={"text.primary"}
          >
            Warning
          </Typography>
        </Box>
      </Box>

      {inStrip ? createPortal(controls, controlsContainer) : controls}
    </Box>
  );
}

AlertsChart.propTypes = {
  controlsContainer: PropTypes.object,
  options: PropTypes.object,
  series: PropTypes.array,
};
