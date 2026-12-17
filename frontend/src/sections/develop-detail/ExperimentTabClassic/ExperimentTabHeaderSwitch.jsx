import React from "react";
import { endpoints } from "src/utils/axios";
import {
  isDevelopEndpointOffered,
  versionedGridWritesOn,
} from "../DataTab/dataAccessGate";
import DsxExperimentTabHeader from "../ExperimentTab/ExperimentTabHeader";
import { useExperimentSurface } from "src/sections/experiment-detail-classic/experimentsBasic";
import ClassicExperimentTabHeader from "./ExperimentTabHeader";

// L3 (the capability contract): the dataset Experiments tab header; see ExperimentTabSwitch.
const ExperimentTabHeaderSwitch = (props) => {
  const surface = useExperimentSurface();
  if (surface === "hidden") return null;
  // The runs leaderboard lists dataset-version runs. Until versioned grid
  // writes are on (dataAccessGate.versionedGridWritesOn), a real backend's
  // experiments carry no dataset version and its experiments list has no
  // opens_in_full_results marker, so the leaderboard would list none of them
  // (EVAL-E2E-027); the classic list shows them. Prototype and unit-test
  // builds keep the leaderboard.
  const runCatalogOffered =
    isDevelopEndpointOffered(endpoints?.develop?.datasetRuns?.list) &&
    versionedGridWritesOn();
  if (surface === "classic" || !runCatalogOffered)
    return <ClassicExperimentTabHeader {...props} />;
  return <DsxExperimentTabHeader {...props} />;
};

export default ExperimentTabHeaderSwitch;
