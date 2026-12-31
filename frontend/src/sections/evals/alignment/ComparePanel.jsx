import React from "react";
import PropTypes from "prop-types";
import { Stack, Typography } from "@mui/material";
import Section from "src/components/section";
import JudgeComparison from "./JudgeComparison";

/** Compare with another judge, on every row the reviewers labelled. */
const ComparePanel = ({ templateId, report }) => {
  // An evaluator that reads no judge model has nothing to compare.
  if (!report.judge_model) return null;
  return (
    <Section
      variant="panel"
      title="Compare with another judge"
      data-testid="w7-compare"
    >
      <Stack gap={1}>
        <Typography typography="s3" color="text.secondary">
          See how another model agrees with the reviewers on the same {report.n}{" "}
          labelled rows. Compare reads stored scores and costs nothing; rows
          without one are scored only when you confirm.
        </Typography>
        <JudgeComparison
          templateId={templateId}
          report={report}
          rows={report.n}
          runLabel="Compare"
          testId="w7-compare"
        />
      </Stack>
    </Section>
  );
};

ComparePanel.propTypes = {
  templateId: PropTypes.string.isRequired,
  report: PropTypes.object.isRequired,
};

export default ComparePanel;
