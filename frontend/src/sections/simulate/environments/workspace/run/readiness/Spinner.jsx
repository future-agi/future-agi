import { CircularProgress } from "@mui/material";
import { withStockDensity } from "src/theme/stock-density";

// A check under way, inside its button.
function Spinner() {
  return <CircularProgress size={12} color="inherit" />;
}

export default withStockDensity(Spinner);
