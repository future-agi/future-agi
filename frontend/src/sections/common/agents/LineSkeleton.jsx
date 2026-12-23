import PropTypes from "prop-types";
import { Skeleton } from "@mui/material";

// A text skeleton as tall as the line of text it stands in for. MUI's text
// Skeleton is 1.2em, which is shorter than our line heights, so a loading
// row would be shorter than the row that replaces it.
/** @param {{ sx?: object, [key: string]: any }} props */
export default function LineSkeleton({ sx, ...rest }) {
  return <Skeleton sx={{ height: "1lh", ...sx }} {...rest} />;
}

LineSkeleton.propTypes = { sx: PropTypes.object };
