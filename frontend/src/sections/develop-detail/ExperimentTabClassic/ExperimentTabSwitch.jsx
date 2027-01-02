import React, { useRef } from "react";
import PropTypes from "prop-types";
import { useNavigate, useParams } from "react-router";
import DsxExperimentTab from "../ExperimentTab/ExperimentTab";
import { LEADERBOARD_URL_KEYS } from "../ExperimentTab/useLeaderboard";
import ClassicExperimentTab from "./ExperimentTab";
import ExperimentTabViewLine from "./ExperimentTabViewLine";
import OtherExperimentsGroup from "./OtherExperimentsGroup";
import { useExperimentTabView } from "./experimentTabView";
import { useOtherExperiments } from "./otherExperiments";
import { OtherExperimentsContext } from "./otherExperimentsContext";

// L3 (the capability contract): the dataset Experiments tab body. Prototype
// builds show the runs view. Every other build shows the experiments list
// (experiments/v2/list/), which has every experiment of the dataset, and over
// its rows an entry to the runs view; the runs view has the way back. Which of
// the two a person last chose is remembered (experimentTabView.js). When
// experimentsBasic is off there is nothing (the launch switch hides the tab).
//
// The runs view also lists, under it, the dataset's experiments it cannot show
// in full (the list's own opens_in_full_results marker). Prototype builds read
// the mock backend, which serves no experiments list and no such marker.
const ExperimentTabSwitch = React.forwardRef((props, ref) => {
  const [shown, setView] = useExperimentTabView();
  const { setRowSelected } = props;
  if (shown === "hidden") return null;
  if (shown === "classic") return <ClassicExperimentTab {...props} ref={ref} />;
  if (shown === "prototype") return <DsxExperimentTab {...props} ref={ref} />;
  if (shown === "runs")
    return (
      <RunsWithOtherExperiments
        {...props}
        ref={ref}
        onBack={() => setView("list")}
      />
    );
  const openRuns = () => {
    // The list selects experiments, the runs view runs: nothing carries over.
    setRowSelected?.([]);
    setView("runs");
  };
  return (
    <ClassicExperimentTab
      {...props}
      ref={ref}
      viewEntry={<ExperimentTabViewLine onClick={openRuns} sx={{ mb: 1 }} />}
    />
  );
});

ExperimentTabSwitch.displayName = "ExperimentTabSwitch";

ExperimentTabSwitch.propTypes = { setRowSelected: PropTypes.func };

const RunsWithOtherExperiments = React.forwardRef(
  ({ onBack, ...props }, ref) => {
    const { dataset } = useParams();
    const navigate = useNavigate();
    const other = useOtherExperiments(dataset);
    // The runs view keeps its search, filters and version in the address, where
    // the Data tab gives `filters` and `version` its own meaning. Going back
    // drops the ones set here and leaves those that were there before.
    const atOpen = useRef(null);
    atOpen.current ??= new URLSearchParams(window.location.search);
    const back = () => {
      const params = new URLSearchParams(window.location.search);
      const own = LEADERBOARD_URL_KEYS.filter(
        (key) => params.has(key) && params.get(key) !== atOpen.current.get(key),
      );
      own.forEach((key) => params.delete(key));
      if (own.length) {
        navigate(
          { pathname: window.location.pathname, search: `?${params}` },
          { replace: true },
        );
      }
      onBack();
    };
    const value = {
      count: other.count,
      pending: other.isPending,
      group: <OtherExperimentsGroup other={other} />,
      byId: Object.fromEntries(other.rows.map((row) => [String(row.id), row])),
    };
    return (
      <OtherExperimentsContext.Provider value={value}>
        <ExperimentTabViewLine back onClick={back} sx={{ px: 1.5, pb: 1 }} />
        <DsxExperimentTab {...props} ref={ref} />
      </OtherExperimentsContext.Provider>
    );
  },
);

RunsWithOtherExperiments.displayName = "RunsWithOtherExperiments";

RunsWithOtherExperiments.propTypes = { onBack: PropTypes.func.isRequired };

export default ExperimentTabSwitch;
