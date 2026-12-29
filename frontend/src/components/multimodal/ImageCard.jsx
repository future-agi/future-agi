import PropTypes from "prop-types";
import { Box, ButtonBase } from "@mui/material";
import { useSingleImageViewContext } from "src/sections/develop-detail/Common/SingleImageViewer/SingleImageContext";
import { normalizeImageSrc } from "./extractMediaSrc";

const ImageCard = ({ image, width = 200 }) => {
  const { setImageUrl } = useSingleImageViewContext();
  const src = normalizeImageSrc(image);

  if (!src) return null;

  return (
    <ButtonBase
      type="button"
      aria-label="Open full-size preview"
      onClick={() => setImageUrl(src)}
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
        key={src}
        src={src}
        alt="Span attribute preview"
        loading="lazy"
        referrerPolicy="no-referrer"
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
