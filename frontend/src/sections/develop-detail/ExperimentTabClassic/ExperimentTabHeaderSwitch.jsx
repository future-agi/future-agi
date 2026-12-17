import React from "react";
import { endpoints } from "src/utils/axios";
import { isDevelopEndpointOffered } from "../DataTab/dataAccessGate";
import DsxExperimentTabHeader from "../ExperimentTab/ExperimentTabHeader";
import { useExperimentSurface } from "src/sections/experiment-detail-classic/experimentsBasic";
import ClassicExperimentTabHeader from "./ExperimentTabHeader";

// L3 (the capability contract): the dataset Experiments tab header; see ExperimentTabSwitch.
const ExperimentTabHeaderSwitch = (props) => {
  const surface = useExperimentSurface();
  if (surface === "hidden") return null;
  const runCatalogOffered = isDevelopEndpointOffered(
    endpoints?.develop?.datasetRuns?.list,
  );
  if (surface === "classic" || !runCatalogOffered)
    return <ClassicExperimentTabHeader {...props} />;
  return <DsxExperimentTabHeader {...props} />;
};

export default ExperimentTabHeaderSwitch;
