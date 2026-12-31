import { useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, ButtonBase, Typography } from "@mui/material";
import { useSingleImageViewContext } from "src/sections/develop-detail/Common/SingleImageViewer/SingleImageContext";
import {
  replayBlockPropsForUrl,
  withoutUrlUserinfo,
} from "src/utils/replay-block";
import { isAllowedImageSrc } from "src/utils/safe-markdown";
import { normalizeImageSrc } from "./extractMediaSrc";

function remoteImageHost(src) {
  try {
    const parsed = new URL(src);
    if (parsed.protocol === "http:" || parsed.protocol === "https:") {
      return parsed.host;
    }
  } catch {
    return "";
  }
  return "";
}

const ImageCard = ({ image, width = 200 }) => {
  const { setImageUrl } = useSingleImageViewContext();
  const [approvedSrc, setApprovedSrc] = useState(null);
  const [failedSrc, setFailedSrc] = useState(null);
  const src = normalizeImageSrc(image);

  if (!src) return null;

  const safeSrc = withoutUrlUserinfo(src);
  const replayProps = replayBlockPropsForUrl(src);
  const canRenderImage = isAllowedImageSrc(src) || approvedSrc === src;

  if (!canRenderImage) {
    const host = remoteImageHost(src);
    return (
      <Box
        {...replayProps}
        sx={{
          display: "inline-flex",
          flexDirection: "column",
          alignItems: "center",
          justifyContent: "center",
          gap: 0.75,
          maxWidth: "100%",
          width,
          minHeight: 80,
          border: "1px dashed",
          borderColor: "divider",
          borderRadius: "4px",
          bgcolor: "background.default",
          px: 1.5,
          py: 1,
          textAlign: "center",
        }}
      >
        <Typography
          variant="caption"
          color="text.secondary"
          noWrap
          sx={{ maxWidth: "100%" }}
        >
          {host ? `External image (${host})` : "External image"}
        </Typography>
        <Button
          type="button"
          size="small"
          variant="outlined"
          aria-label={host ? `Load image from ${host}` : "Load image"}
          onClick={(event) => {
            event.stopPropagation();
            setApprovedSrc(src);
          }}
        >
          Load image
        </Button>
      </Box>
    );
  }

  if (failedSrc === src) {
    return (
      <Box
        role="status"
        sx={{
          display: "inline-flex",
          alignItems: "center",
          justifyContent: "center",
          maxWidth: "100%",
          width,
          minHeight: 80,
          border: "1px dashed",
          borderColor: "divider",
          borderRadius: "4px",
          px: 1,
        }}
      >
        <Typography variant="caption" color="text.secondary">
          Unavailable
        </Typography>
      </Box>
    );
  }

  return (
    <ButtonBase
      type="button"
      {...replayProps}
      aria-label="Open full-size preview"
      onClick={() => setImageUrl(safeSrc)}
      sx={{
        display: "inline-block",
        maxWidth: "100%",
        borderRadius: "4px",
        border: "1px solid",
        borderColor: "divider",
        overflow: "hidden",
        bgcolor: "background.default",
        "&:focus-visible": {
          outline: "2px solid",
          outlineColor: "primary.main",
        },
      }}
    >
      <Box
        component="img"
        key={safeSrc}
        src={safeSrc}
        alt="Span attribute preview"
        loading="lazy"
        referrerPolicy="no-referrer"
        onError={() => setFailedSrc(src)}
        sx={{
          display: "block",
          maxWidth: width,
          maxHeight: width,
          width: "auto",
          height: "auto",
          objectFit: "contain",
        }}
      />
    </ButtonBase>
  );
};

ImageCard.propTypes = {
  image: PropTypes.string,
  width: PropTypes.number,
};

export default ImageCard;
