import React from "react";
import DsxExperimentTabHeader from "../ExperimentTab/ExperimentTabHeader";
import ClassicExperimentTabHeader from "./ExperimentTabHeader";
import { useExperimentTabView } from "./experimentTabView";

// L3 (the capability contract): the dataset Experiments tab header; it goes
// with the body ExperimentTabSwitch shows (experimentTabView.js).
const ExperimentTabHeaderSwitch = (props) => {
  const [shown] = useExperimentTabView();
  if (shown === "hidden") return null;
  if (shown === "classic" || shown === "list")
    return <ClassicExperimentTabHeader {...props} />;
  return <DsxExperimentTabHeader {...props} />;
};

export default ExperimentTabHeaderSwitch;
