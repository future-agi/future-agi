import { Skeleton } from "@mui/material";
import { withStockDensity } from "src/theme/stock-density";

const LoaderForCustomVoices = () => {
  return (
    <>
      <Skeleton width={"150px"} height={"20px"} />
      <Skeleton width={"150px"} height={"20px"} />
      <Skeleton width={"150px"} height={"20px"} />
      <Skeleton width={"150px"} height={"20px"} />
    </>
  );
};

export default withStockDensity(LoaderForCustomVoices);
