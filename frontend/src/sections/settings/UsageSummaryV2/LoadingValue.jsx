import PropTypes from "prop-types";
import { Box, Skeleton } from "@mui/material";

export default function LoadingValue({ loading, children }) {
  if (!loading) return children;
  return (
    <Skeleton
      component="span"
      variant="rounded"
      sx={{ display: "inline", bgcolor: "divider", borderRadius: "4px" }}
    >
      <Box component="span">{children}</Box>
    </Skeleton>
  );
}

LoadingValue.propTypes = {
  loading: PropTypes.bool,
  children: PropTypes.node,
};
