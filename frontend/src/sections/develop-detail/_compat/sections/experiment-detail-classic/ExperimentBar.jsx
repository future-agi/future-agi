import { Box, Tab, Tabs } from "@mui/material";
import React from "react";
import { useLocation, useNavigate, useParams } from "react-router";
import SvgColor from "src/components/svg-color";
import ExperimentRunControl from "src/sections/develop-detail/_compat/sections/common/ExperimentRunControl/ExperimentRunControl";

// Census §A: both working legacy destinations remain visible and enabled.
import { CLASSIC_EXPERIMENT_COPY } from "src/launch/classicExperimentCopy";

const TabOptions = [
  { label: "Data", value: "data", icon: "/assets/icons/navbar/ic_llm.svg" },
  {
    label: CLASSIC_EXPERIMENT_COPY.summaryLabel,
    value: "summary",
    icon: "/assets/icons/ic_summary.svg",
  },
];

const ExperimentBar = () => {
  const location = useLocation();
  const navigate = useNavigate();
  const { experimentId } = useParams();
  const currentTab = location.pathname.split("/").pop();

  return (
    <Box
      sx={{
        borderBottom: 1,
        borderColor: "divider",
        paddingX: 2.5,
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
      }}
    >
      <Box>
        <Tabs
          value={currentTab}
          sx={{ boxShadow: "none" }}
          onChange={(e, value) => {
            const currentParams = new URLSearchParams(location.search);
            // Keep existing params (datasetId, payload, etc.)
            const queryString = currentParams.toString();

            navigate(
              `/dashboard/develop/experiment/${experimentId}/${value}?${queryString}`,
              { replace: true },
            );
          }}
        >
          {TabOptions.map((tab) => (
            <Tab
              key={tab.value}
              icon={<SvgColor src={tab.icon} />}
              iconPosition="start"
              label={tab.label}
              value={tab.value}
            />
          ))}
        </Tabs>
      </Box>
      <ExperimentRunControl experimentId={experimentId} />
    </Box>
  );
};

export default ExperimentBar;
