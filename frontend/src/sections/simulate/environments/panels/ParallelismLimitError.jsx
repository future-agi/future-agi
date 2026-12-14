import { Link as RouterLink } from "react-router-dom";
import { Link } from "@mui/material";
import { paths } from "src/routes/paths";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";
import { MAX_PARALLELISM } from "../parallelism.constants";

export default function ParallelismLimitError() {
  const { isCloud } = useDeploymentMode();
  return (
    <>
      You can run up to {MAX_PARALLELISM} parallel worlds
      {isCloud ? " on your current plan. " : ". "}
      {isCloud && (
        <Link
          component={RouterLink}
          to={paths.dashboard.settings.billing}
          target="_blank"
          rel="noopener noreferrer"
          color="inherit"
          underline="always"
        >
          Upgrade your plan
        </Link>
      )}
      {isCloud && " to run more."}
    </>
  );
}
