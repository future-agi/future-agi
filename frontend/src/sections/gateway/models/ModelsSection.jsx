import React from "react";
import { useLocation, useParams } from "react-router-dom";

import { paths } from "src/routes/paths";

import GatewayRedirect from "../shell/GatewayRedirect";
import AutoRoutingPage from "./auto/AutoRoutingPage";
import ModelCatalogPage from "./catalog/ModelCatalogPage";
import OrgModelsPage from "./catalog/OrgModelsPage";
import ModelDetailPage from "./detail/ModelDetailPage";
import { useManagedModelsStatus } from "./hooks/useManagedModels";
import { modelIdFromParams } from "./modelLinks";

const MODEL_SECTION_TABS = new Set(["auto", "catalog", "your"]);

// /models lists the managed catalog when offered, or the organization's
// configured models when the deployment explicitly reports available:false.
// /models/your always exposes the own-provider index, including when the
// managed catalog is available. Auto routing and detail links stay independent.
// Unknown/failed managed status retains the catalog's loading/Retry states;
// it is not evidence that the deployment offers no managed models.
const ModelsSection = () => {
  const params = useParams();
  const { pathname } = useLocation();
  const status = useManagedModelsStatus();
  const base = paths.dashboard.gateway.models;
  const suffix = pathname.startsWith(`${base}/`)
    ? pathname.slice(base.length + 1)
    : "";
  const segment = suffix.split("/")[0];
  const tab =
    params.tab || (MODEL_SECTION_TABS.has(segment) ? segment : "");
  if (tab === "auto") return <AutoRoutingPage />;
  if (tab === "catalog") {
    return <GatewayRedirect to={paths.dashboard.gateway.models} />;
  }
  if (modelIdFromParams(params)) return <ModelDetailPage />;
  if (tab === "your" || status.data?.available === false) {
    return <OrgModelsPage catalogOffered={status.data?.available === true} />;
  }
  return <ModelCatalogPage />;
};

export default ModelsSection;
