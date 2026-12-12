import React, { useRef, useEffect, useState } from "react";
import PropTypes from "prop-types";
import { Box, ButtonBase, Typography, Stack } from "@mui/material";

import ConversationCard from "./ConversationCard";
import SvgColor from "src/components/svg-color";
import { useTraceDrawerStore } from "../TracesDrawer/useTraceDrawerStore";
import { getVisiblePercentage } from "./common";
import { throttle } from "lodash";
import { isSideUnavailable } from "src/components/traceDetailDrawer/contentUnavailable";
import { parsePath } from "src/sections/common/Values/faPath";
import { SESSION_TURN_COLUMNS } from "./sessionTurnFields";

// ConversationCard draws its copy button in the bubble's top-right corner
// (24px small icon button). The role label row leaves room for it, so a short
// reply such as "Yes." still shows its whole label beside the button.
const ROLE_LABEL_ROW_SX = { pr: "32px" };

const Conversation = ({
  human,
  ai,
  activeSessionId,
  contentUnavailable,
  fields,
}) => {
  const { viewType } = useTraceDrawerStore();
  const containerRef = useRef(null);
  const humanRef = useRef(null);
  const aiRef = useRef(null);
  const [showButton, setShowButton] = useState(null); // 'human' or 'ai' or null

  // The Human card shows the input side, the AI card the output side. A
  // listed side's text is only the stored preview; unknown names are ignored.
  const sides = { content_unavailable: contentUnavailable };
  const humanUnavailable = isSideUnavailable(sides, "input");
  const aiUnavailable = isSideUnavailable(sides, "output");

  // A chosen turn field reads from the input or output side named by its
  // path's root; it is only a preview when that side is listed.
  const isFieldUnavailable = (field) => {
    const { column } = parsePath(field?.path, {
      columns: SESSION_TURN_COLUMNS,
    });
    if (column === "input") return humanUnavailable;
    if (column === "output") return aiUnavailable;
    return false;
  };

  const Inputvalue = {
    cellValue: human,
  };

  const Outputvalue = {
    cellValue: ai,
  };

  const Inputcolumn = {
    headerName: "Human",
    dataType: typeof human,
  };

  const Outputcolumn = {
    headerName: "AI",
    dataType: typeof ai,
  };

  useEffect(() => {
    const container = containerRef?.current;
    if (!container) return;

    const checkVisibility = () => {
      const containerRect = container?.getBoundingClientRect();
      const humanRect = humanRef?.current?.getBoundingClientRect();
      const aiRect = aiRef?.current?.getBoundingClientRect();

      if (!humanRect || !aiRect) return;

      const humanVisiblePercent = getVisiblePercentage(
        humanRect,
        containerRect,
      );
      const aiVisiblePercent = getVisiblePercentage(aiRect, containerRect);

      const isHumanVisible = humanVisiblePercent >= 20;
      const isAiVisible = aiVisiblePercent >= 20;

      if (!isHumanVisible && isAiVisible) {
        setShowButton("human");
      } else if (!isAiVisible && isHumanVisible) {
        setShowButton("ai");
      } else if (!isHumanVisible && !isAiVisible) {
        const scrollTop = container.scrollTop;
        const midpoint = container.scrollHeight / 2;
        setShowButton(scrollTop < midpoint ? "ai" : "human");
      } else {
        setShowButton(null);
      }
    };

    const throttledCheckVisibility = throttle(checkVisibility, 300, {
      leading: true,
      trailing: true,
    });

    container.addEventListener("scroll", throttledCheckVisibility);
    throttledCheckVisibility();

    return () => {
      container.removeEventListener("scroll", throttledCheckVisibility);
      throttledCheckVisibility.cancel?.();
    };
  }, [viewType, activeSessionId]);

  const scrollToElement = (ref) => {
    const container = containerRef?.current;
    const element = ref?.current;
    if (!container || !element) return;

    const offset = ref === humanRef ? 50 : 20; // Different offset per element
    container.scrollTo({
      top: element.offsetTop - offset,
      behavior: "smooth",
    });
  };

  if (fields !== undefined) {
    return (
      <Stack
        gap={2}
        sx={{ height: "100%", overflowY: "auto", p: 2, minWidth: 0 }}
      >
        {fields.map((field, index) => (
          <Box
            key={`${field.path}-${index}`}
            sx={{
              position: "relative",
              border: 1,
              borderColor: "divider",
              borderRadius: 1,
              p: 1.5,
              minWidth: 0,
            }}
          >
            <Typography variant="subtitle2" sx={ROLE_LABEL_ROW_SX}>
              {field.label}
            </Typography>
            {field.found ? (
              <ConversationCard
                value={{ cellValue: field.value }}
                column={{
                  headerName: field.label,
                  dataType: typeof field.value,
                }}
                contentUnavailable={isFieldUnavailable(field)}
              />
            ) : (
              <Typography variant="body2" color="text.secondary">
                Unavailable in this turn
              </Typography>
            )}
          </Box>
        ))}
        {fields.length === 0 && (
          <Typography variant="body2" color="text.secondary">
            No input or output fields selected.
          </Typography>
        )}
      </Stack>
    );
  }

  return (
    <Box
      sx={{
        position: "relative",
        height: "100%",
        minWidth: 0,
        backgroundColor: "background.paper",
      }}
    >
      <Box
        ref={containerRef}
        sx={{
          display: "flex",
          flexDirection: "column",
          rowGap: "50px",
          height: "100%",
          overflowY: "scroll",
          overflowX: "hidden",
          py: 4,
          minWidth: 0,
        }}
      >
        {/* Human Conversation */}
        <Box
          ref={humanRef}
          sx={{
            display: "flex",
            justifyContent: "flex-start",
            position: "relative",
            marginLeft: 10,
            minWidth: 0,
          }}
        >
          <Box
            sx={{
              height: "35px",
              width: "35px",
              borderRadius: "50%",
              position: "absolute",
              left: "-50px",
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
            }}
          >
            <SvgColor
              src="/icons/runTest/ic_user.svg"
              sx={{
                height: "16px",
                width: "16px",
                bgcolor: "text.secondary",
              }}
            />
          </Box>
          <Box
            sx={{
              position: "relative",
              border: "1px solid",
              borderColor: "divider",
              borderRadius: "4px",
              backgroundColor: "background.paper",
              padding: "12px",
              maxWidth: "100%",
              minWidth: 0,
            }}
          >
            <Stack gap={0} mb={1} sx={ROLE_LABEL_ROW_SX}>
              <Typography
                sx={{
                  typography: "s1",
                  fontWeight: "fontWeightMedium",
                  color: "text.primary",
                }}
              >
                Human
              </Typography>
            </Stack>
            <ConversationCard
              value={Inputvalue}
              column={Inputcolumn}
              contentUnavailable={humanUnavailable}
            />
          </Box>
        </Box>

        {/* AI Conversation */}
        <Box
          ref={aiRef}
          sx={{
            display: "flex",
            justifyContent: "flex-end",
            position: "relative",
            marginRight: 10,
            minWidth: 0,
          }}
        >
          <Box
            sx={{
              height: "35px",
              width: "35px",
              borderRadius: "50%",
              bgcolor: "action.hover",
              position: "absolute",
              right: "-50px",
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
            }}
          >
            <SvgColor
              src="/assets/icons/ic_bot.svg"
              sx={{
                height: "16px",
                width: "16px",
                bgcolor: "action.hover",
              }}
            />
          </Box>

          <Box
            sx={{
              position: "relative",
              border: "1px solid",
              borderColor: "primary.main",
              borderRadius: "4px",
              backgroundColor: "background.paper",
              padding: "12px",
              maxWidth: "100%",
              minWidth: 0,
            }}
          >
            <Stack gap={0} mb={1} sx={ROLE_LABEL_ROW_SX}>
              <Typography
                sx={{
                  typography: "s1",
                  fontWeight: "fontWeightMedium",
                  color: "text.primary",
                }}
              >
                AI
              </Typography>
            </Stack>
            <ConversationCard
              value={Outputvalue}
              column={Outputcolumn}
              contentUnavailable={aiUnavailable}
            />
          </Box>
        </Box>

        {showButton && (
          <ButtonBase
            onClick={() =>
              scrollToElement(showButton === "human" ? humanRef : aiRef)
            }
            sx={{
              display: "flex",
              flexDirection: "row",
              alignItems: "center",
              position: "absolute",
              top: showButton === "human" ? "unset" : 20,
              bottom: showButton === "ai" ? "unset" : 20,
              right: 10,
              gap: 1.5,
            }}
          >
            <Box
              sx={{
                height: "27px",
                width: "27px",
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
                bgcolor: "divider",
                borderRadius: "50%",
              }}
            >
              <SvgColor
                src="/assets/icons/custom/lucide--chevron-down.svg"
                sx={{
                  height: 20,
                  width: 20,
                  rotate: showButton === "human" ? "180deg" : "0deg",
                  bgcolor: "primary.main",
                }}
              />
            </Box>
            <Typography
              sx={{
                bgcolor: "transparent",
              }}
              color={"primary.main"}
              typography="s2_1"
              fontWeight={"fontWeightMedium"}
            >
              {showButton === "human" ? <>View Input</> : <>View Output</>}
            </Typography>
          </ButtonBase>
        )}
      </Box>
    </Box>
  );
};

Conversation.propTypes = {
  fields: PropTypes.array,
  human: PropTypes.any,
  ai: PropTypes.any,
  activeSessionId: PropTypes.string,
  contentUnavailable: PropTypes.arrayOf(PropTypes.string),
};

export default Conversation;
