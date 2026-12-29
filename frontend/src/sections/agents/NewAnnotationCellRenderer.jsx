import React from "react";
import { Box, Typography } from "@mui/material";
import PropTypes from "prop-types";
import Iconify from "src/components/iconify";
import { ShowComponent } from "src/components/show";
import { ANNOTATION_TYPES } from "src/utils/constant.js";
import CustomTooltip from "src/components/tooltip";

const CELL_WRAPPER_STYLE = {
  width: "100%",
  height: "100%",
  display: "flex",
  paddingX: "10px",
  alignItems: "center",
  textOverflow: "ellipsis",
  overflow: "hidden",
  gap: "8px",
  whiteSpace: "nowrap",
};

/** `value` as text. A score can hold any JSON, and React draws no object: one
 * that a list could not read as an answer is written out. */
const asText = (value) =>
  value !== null && typeof value === "object"
    ? JSON.stringify(value)
    : String(value);

/** An average as it is read: at most two decimals ("1.67"). */
const numberText = (value) =>
  typeof value === "number" ? String(Number(value.toFixed(2))) : asText(value);

/** `text`, and of how many answers it is the average: "1.67 (3)". */
const AverageText = ({ text, count, sx }) => (
  <CustomTooltip
    arrow
    size="small"
    show={count > 1}
    title={`Average of ${count} answers`}
  >
    <Typography
      typography="s2_1"
      fontWeight={"fontWeightRegular"}
      sx={{
        overflow: "hidden",
        textOverflow: "ellipsis",
        whiteSpace: "nowrap",
        ...sx,
      }}
    >
      {count > 1 ? `${text} (${count})` : text}
    </Typography>
  </CustomTooltip>
);
AverageText.propTypes = {
  text: PropTypes.string,
  count: PropTypes.number,
  sx: PropTypes.object,
};

const NewAnnotationCellRenderer = ({
  annotationType,
  isAverage = false,
  settings = {},
  value,
  data,
  answerCount,
  justifyContent = "flex-start",
  originType = "voiceObservability",
}) => {
  // How many answers `value` is the average of, where the row says it.
  const count = (isAverage && answerCount?.(data)) || 1;
  if (value === null || value === undefined) {
    return (
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          height: "100%",
          width: "100%",
          px: 1,
          justifyContent: "center",
        }}
      >
        <Typography
          typography="s2_1"
          fontWeight={"fontWeightRegular"}
          sx={{
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
          }}
        >
          {"-"}
        </Typography>
      </Box>
    );
  }

  if (annotationType === ANNOTATION_TYPES.NUMERIC) {
    return (
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          height: "100%",
          width: "100%",
          px: 1,
          justifyContent: "center",
        }}
      >
        <AverageText text={numberText(value)} count={count} />
      </Box>
    );
  }

  if (annotationType === ANNOTATION_TYPES.THUMBS_UP_DOWN) {
    // avg: value = { thumbs_up: N, thumbs_down: N }
    if (isAverage && value && typeof value === "object") {
      const thumbsUp = value.thumbs_up ?? value.thumbsUp ?? 0;
      const thumbsDown = value.thumbs_down ?? value.thumbsDown ?? 0;
      return (
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1,
            width: "100%",
            height: "100%",
            justifyContent: "center",
          }}
        >
          <Iconify icon="solar:like-linear" color="text.secondary" />
          <Typography typography="s2_1">{thumbsUp}</Typography>
          <Iconify icon="solar:dislike-linear" color="status.danger.fg" />
          <Typography typography="s2_1">{thumbsDown}</Typography>
        </Box>
      );
    }
    // individual: value = 0/"down" (thumbs down) or 100/"up" (thumbs up)
    const isUp = value === 100 || value === "up";
    const isDown = value === 0 || value === "down";
    return (
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 1,
          width: "100%",
          height: "100%",
          justifyContent: "center",
        }}
      >
        <ShowComponent condition={isUp}>
          <Iconify
            icon="solar:like-linear"
            sx={{ bgColor: "action.hover" }}
            color={"text.secondary"}
          />
        </ShowComponent>
        <ShowComponent condition={isDown}>
          <Iconify icon="solar:dislike-linear" color={"status.danger.fg"} />
        </ShowComponent>
      </Box>
    );
  }
  if (annotationType === ANNOTATION_TYPES.CATEGORICAL) {
    const containerStyles =
      originType === "Tracing"
        ? CELL_WRAPPER_STYLE
        : {
            display: "flex",
            gap: 0.5,
            width: "100%",
            px: 1,
            padding: "10px",
            maxHeight: "80px",
            overflow: "hidden",
            flexWrap: "wrap",
            alignContent: "flex-start",
            justifyContent,
          };

    if (isAverage && value && typeof value === "object") {
      const averageEntries = Object.entries(value).filter(
        ([, count]) => count !== 0,
      );
      const averageTooltipContent = (
        <Box
          sx={{
            display: "flex",
            gap: 0.5,
            flexWrap: "wrap",
            p: "4px",
            maxWidth: "250px",
          }}
        >
          {averageEntries.map(([label, count], index) => (
            <Box
              key={`${label}-${index}`}
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 0.75,
                border: "1px solid",
                borderColor: "divider",
                borderRadius: "4px",
                backgroundColor: "action.hover",
                px: 1,
                py: 0.5,
                height: "24px",
              }}
            >
              <Typography typography="s2_1">{label}</Typography>
              <Box
                sx={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "center",
                  backgroundColor: "action.hover",
                  borderRadius: "50%",
                  minWidth: 20,
                  height: 20,
                  px: 0.5,
                }}
              >
                <Typography
                  typography="s2_1"
                  color="text.secondary"
                  sx={{ fontSize: 11, lineHeight: 1 }}
                >
                  {asText(count)}
                </Typography>
              </Box>
            </Box>
          ))}
        </Box>
      );
      return (
        <CustomTooltip
          size="small"
          arrow={true}
          show={true}
          title={averageTooltipContent}
        >
          <Box sx={{ ...containerStyles }}>
            {averageEntries.map(([label, count], index) => (
              <Box
                key={`${label}-${index}`}
                sx={{
                  display: "flex",
                  alignItems: "center",
                  gap: 0.75,
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: "4px",
                  backgroundColor: "action.hover",
                  px: 1,
                  py: 0.5,
                  height: "24px",
                }}
              >
                <Typography typography="s2_1">{label}</Typography>

                <Box
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "center",
                    backgroundColor: "action.hover",
                    borderRadius: "50%",
                    minWidth: 20,
                    height: 20,
                    px: 0.5,
                  }}
                >
                  <Typography
                    typography="s2_1"
                    color="text.secondary"
                    sx={{ fontSize: 11, lineHeight: 1 }}
                  >
                    {asText(count)}
                  </Typography>
                </Box>
              </Box>
            ))}
          </Box>
        </CustomTooltip>
      );
    }

    const labels = Array.isArray(value)
      ? value.map(asText)
      : asText(value)
          .split(",")
          .map((v) => v.trim())
          .filter(Boolean);

    const labelsTooltipContent = (
      <Box
        sx={{
          display: "flex",
          gap: 0.5,
          flexWrap: "wrap",
          p: "4px",
          maxWidth: "250px",
        }}
      >
        {labels.map((label, index) => (
          <Box
            key={`${label}-${index}`}
            sx={{
              border: "1px solid",
              borderColor: "divider",
              borderRadius: "4px",
              backgroundColor: "action.hover",
              px: 1,
              height: "24px",
            }}
          >
            <Typography typography="s2_1">{label}</Typography>
          </Box>
        ))}
      </Box>
    );

    return (
      <CustomTooltip
        arrow={true}
        size="small"
        show={true}
        title={labelsTooltipContent}
      >
        <Box sx={{ ...containerStyles }}>
          {labels.map((label, index) => (
            <Box
              key={`${label}-${index}`}
              sx={{
                border: "1px solid",
                borderColor: "divider",
                borderRadius: "4px",
                backgroundColor: "action.hover",
                px: 1,
                height: "24px",
              }}
            >
              <Typography typography="s2_1">{label}</Typography>
            </Box>
          ))}
        </Box>
      </CustomTooltip>
    );
  }

  if (annotationType === ANNOTATION_TYPES.STAR) {
    const noOfStars = settings?.noOfStars ?? 5;
    const stars = Number(value) || 0;
    const filled = Math.max(0, Math.round(stars));
    // Whole stars alone would hide a fraction, and that it is an average.
    const isWritten = count > 1 || filled !== stars;
    const width = isWritten ? 16 : 23;
    return (
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 1,
          height: "100%",
          justifyContent,
        }}
      >
        {Array.from({ length: filled }).map((_, index) => (
          <Iconify
            key={index}
            icon="solar:star-bold"
            sx={{ fontSize: "inherit", flexShrink: 0 }}
            width={width}
            color="status.warning.solid"
          />
        ))}
        <ShowComponent condition={noOfStars !== undefined}>
          {Array.from({ length: noOfStars - filled }).map((_, index) => (
            <Iconify
              key={index}
              icon="solar:star-linear"
              width={width}
              sx={{
                fontSize: "inherit",
                color: "status.warning.solid",
                flexShrink: 0,
              }}
            />
          ))}
        </ShowComponent>
        <ShowComponent condition={isWritten}>
          <AverageText
            text={numberText(stars)}
            count={count}
            sx={{ minWidth: 0 }}
          />
        </ShowComponent>
      </Box>
    );
  }

  return (
    <CustomTooltip arrow={true} size="small" show={true} title={asText(value)}>
      <Box
        sx={{
          width: "100%",
          padding: "10px",
          overflow: "hidden",
        }}
      >
        <Typography
          typography="s2_1"
          sx={
            originType === "Tracing"
              ? {
                  whiteSpace: "normal",
                  wordBreak: "break-word",
                  display: "-webkit-box",
                  WebkitLineClamp: 1,
                  WebkitBoxOrient: "vertical",
                  overflow: "hidden",
                }
              : {
                  whiteSpace: "normal",
                  wordBreak: "break-word",
                  display: "-webkit-box",
                  WebkitLineClamp: 3,
                  WebkitBoxOrient: "vertical",
                  overflow: "hidden",
                }
          }
        >
          {asText(value)}
        </Typography>
      </Box>
    </CustomTooltip>
  );
};

export default NewAnnotationCellRenderer;
NewAnnotationCellRenderer.propTypes = {
  annotationType: PropTypes.string,
  isAverage: PropTypes.bool,
  value: PropTypes.any,
  data: PropTypes.object,
  answerCount: PropTypes.func,
  settings: PropTypes.object,
  justifyContent: PropTypes.string,
  originType: PropTypes.string,
};
