import { Tab } from "@mui/material";

import { CustomTabs } from "src/components/tabs/tabs";
import BetaChip from "../fixmyagent/BetaChip";

interface RunTabsProps {
  tab: string;
  onChange: (tab: string) => void;
  resultsLabel: string;
  showTrials: boolean;
  trialsCount: number;
  selfImprovementOpen: boolean;
  backed: boolean;
  showReportTab: boolean;
}

export default function RunTabs({
  tab,
  onChange,
  resultsLabel,
  showTrials,
  trialsCount,
  selfImprovementOpen,
  backed,
  showReportTab,
}: RunTabsProps) {
  return (
    <CustomTabs
      value={tab}
      onChange={(_, v) => onChange(v)}
      sx={{
        boxShadow: "none",
        borderBottom: "1px solid",
        borderColor: "divider",
        mb: 2,
      }}
    >
      <Tab value="tasks" label={resultsLabel} />
      {showTrials && (
        <Tab
          value="trials"
          disabled={!selfImprovementOpen}
          label={
            <>
              {trialsCount > 0 ? `Trials (${trialsCount})` : "Trials"}
              {!selfImprovementOpen && <BetaChip />}
            </>
          }
        />
      )}
      <Tab value="analytics" label="Analytics" />
      {backed && <Tab value="evaluate" label="Evaluate" />}
      {backed && <Tab value="insights" label="Insights" />}
      {showReportTab && <Tab value="report" label="Report" />}
      <Tab value="logs" label="Logs" />
    </CustomTabs>
  );
}
