import { Box, Typography, Link } from "@mui/material";
import PropTypes from "prop-types";
import React from "react";
import FormTextFieldV2 from "src/components/FormTextField/FormTextFieldV2";
import CreateNewAgentCards from "../../CreateNewAgentCards";
import { mediumLabelSx } from "../../fields/fieldStyles";
import KnowledgeBaseField from "../../fields/KnowledgeBaseField";

const AgentBehaviourStep = ({ control }) => {
  return (
    <Box display={"flex"} flexDirection={"column"} gap={3}>
      <Box display={"flex"} flexDirection={"column"}>
        <Typography
          typography="m2"
          fontWeight="fontWeightMedium"
          color="text.primary"
        >
          Behavior Configuration
        </Typography>
        <Typography
          typography="s1"
          fontWeight="fontWeightRegular"
          color="text.secondary"
        >
          Define how your agent thinks, responds, and handles interactions.
        </Typography>
      </Box>
      <Box display="flex" flexDirection="column" gap={2}>
        <FormTextFieldV2
          control={control}
          fieldName="description"
          label="Prompt / Chains"
          required
          placeholder={
            "Write your agent’s system prompt, instructions, workflows, and conversation logic. You can define personality, tone, rules, and conversation flows.\nExample: ‘You are a friendly support agent…’"
          }
          size="small"
          multiline
          rows={7}
          fullWidth
          sx={mediumLabelSx}
        />
        <Box mt={1}>
          <Box
            display="flex"
            justifyContent="space-between"
            alignItems="center"
          >
            <Typography typography="m2" fontWeight="fontWeightMedium">
              Knowledge Base
            </Typography>
            <Link
              href="https://docs.futureagi.com/docs/knowledge-base"
              color="status.info.fg"
              target="_blank"
              rel="noopener noreferrer"
              fontWeight="fontWeightMedium"
              fontSize="11px"
              sx={{ textDecoration: "underline" }}
            >
              Learn more
            </Link>
          </Box>

          <Typography variant="body2" color="text.secondary">
            Provide domain-specific information to help agent behaviour as per
            your business use-case
          </Typography>
        </Box>
        <KnowledgeBaseField control={control} sx={mediumLabelSx} />
        <CreateNewAgentCards
          title={"Commit message"}
          subtitle={
            "Add a short description of what is it in this version for commit history tracking"
          }
        >
          <Box display="flex" flexDirection="column">
            <FormTextFieldV2
              control={control}
              required
              fieldName="commitMessage"
              label="Commit Message"
              placeholder="My first version"
              size="small"
              fullWidth
              sx={mediumLabelSx}
            />
          </Box>
        </CreateNewAgentCards>
      </Box>
    </Box>
  );
};

AgentBehaviourStep.propTypes = {
  control: PropTypes.object,
  errors: PropTypes.object,
  trigger: PropTypes.func,
};

export default AgentBehaviourStep;
