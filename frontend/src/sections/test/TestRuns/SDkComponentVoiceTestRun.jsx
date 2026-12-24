import PersonalKeySnippet, {
  PersonalKeyControl,
} from "src/sections/keys/view/PersonalKeySnippet";
import { usePersonalKeyText } from "src/components/personal-key-snippet-context";
import { Box, Skeleton } from "@mui/material";
import { useQuery } from "@tanstack/react-query";
import PropTypes from "prop-types";
import React from "react";
import { useParams } from "react-router";
import InstructionCodeCopy from "src/sections/project/NewProject/InstructionCodeCopy";
import InstructionTitle from "src/sections/project/NewProject/InstructionTitle";
import { AGENT_TYPES } from "src/sections/agents/constants";
import axios, { endpoints } from "src/utils/axios";

const SDkComponentVoiceTestRun = ({ agentType }) => {
  const { testId } = useParams();
  const withPersonalKey = usePersonalKeyText();
  const { data: codeData, isLoading } = useQuery({
    queryKey: ["test-run-sdk-component-voice", testId],
    queryFn: () => axios.get(endpoints.runTests.getVoiceSDKCode(testId)),
    select: (d) => d?.data?.result,
  });

  const languageTab = "python";
  const cleanCode = (code) => {
    if (typeof code !== "string") return "Code not available";
    return code.replace(/^\n+/, "").replace(/\n+$/, "");
  };

  const getCodeBySection = (section) => {
    return withPersonalKey(cleanCode(codeData?.[section]));
  };
  if (isLoading) {
    return <Skeleton height={900} width={600} />;
  }
  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 2,
        width: "600px",
        justifyContent: "center",
        mx: "auto",
        paddingBottom: 2,
      }}
    >
      <PersonalKeyControl />
      <InstructionTitle title="Step 1: Install the SDK" />
      <InstructionCodeCopy
        text={getCodeBySection("installation_guide")}
        language={languageTab}
      />

      <InstructionTitle title="Step 2: Copy the run test ID" />
      <InstructionCodeCopy
        text={getCodeBySection("run_test_id")}
        language={languageTab}
      />

      {agentType !== AGENT_TYPES.VOICE && (
        <>
          <InstructionTitle title="Step 3: Create a simulation run" />
          <InstructionCodeCopy
            text={getCodeBySection("sdk_code")}
            language={languageTab}
          />
        </>
      )}
    </Box>
  );
};

SDkComponentVoiceTestRun.propTypes = {
  agentType: PropTypes.string,
};

export default function SimulationSnippet(props) {
  return (
    <PersonalKeySnippet>
      <SDkComponentVoiceTestRun {...props} />
    </PersonalKeySnippet>
  );
}
