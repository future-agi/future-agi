import { useNavigate } from "react-router-dom";
import { paths } from "src/routes/paths";
import EnvironmentCatalogueView from "./catalogue/EnvironmentCatalogueView";

/**
 * Full T29 Environment Catalogue mounted at `/dashboard/simulate/environments/templates`.
 */
export default function PrebuiltEnvironmentsBrowse() {
  const navigate = useNavigate();

  return (
    <EnvironmentCatalogueView
      onBack={() => navigate(paths.dashboard.simulate.environments.root)}
    />
  );
}
