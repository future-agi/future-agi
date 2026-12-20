import { Skeleton } from "@mui/material";
import PropTypes from "prop-types";
import { withStockDensity } from "src/theme/stock-density";

const LoadingSkeleton = ({ sx }) => {
  return (
    <Skeleton
      animation="pulse"
      sx={{
        height: "200px",
        width: "100%",
        borderRadius: "4px",
        ...sx,
      }}
    />
  );
};

LoadingSkeleton.propTypes = {
  sx: PropTypes.object,
};

export default withStockDensity(LoadingSkeleton);
