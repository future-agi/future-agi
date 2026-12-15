import React, { useState } from "react";
import PropTypes from "prop-types";
import { useSearchParams } from "react-router-dom";
import {
  Box,
  CircularProgress,
  List,
  ListItemButton,
  Stack,
  Typography,
} from "@mui/material";
import Section from "src/components/section";
import { hasAlignmentRoutes, useAgreement } from "./alignmentApi";
import { isSurfaceShown } from "src/launch/launchSwitch";
import {
  agreementPairsForView,
  agreementReportForView,
  sourceLine,
} from "./agreementModel";
import SourceReport from "./SourceReport";
import DisagreementsTable from "./DisagreementsTable";
import ComparePanel from "./ComparePanel";
import ImproveJudgePanel from "./ImproveJudgePanel";
import TrainJudgePanel from "./TrainJudgePanel";
import ConfidencePanel from "./ConfidencePanel";
import CheckedVersions from "./CheckedVersions";
import StoredAgreement from "./StoredAgreement";

/**
 * Evals › <eval> › Agreement (W7-6, W7-1): every label source this eval's
 * verdicts can be checked against (dataset labels, judge reviews, run
 * feedback), one source's agreement report (Cohen's kappa, exact agreement,
 * confusion matrix), disagreements with reviewers' notes, judge comparison,
 * instruction improvement, training-set split export, and decision confidence.
 */
const AdvancedAgreementTab = ({ templateId, evalData }) => {
  const [searchParams] = useSearchParams();
  const [sourceKey, setSourceKey] = useState(
    () => searchParams.get("source") || null,
  );
  const params = {
    source: sourceKey,
    dataset_id: sourceKey ? null : searchParams.get("dataset"),
    label_id: sourceKey ? null : searchParams.get("label"),
    include: "pairs",
  };
  const { data, isError, refetch } = useAgreement(templateId, params, {
    keepPrevious: true,
  });
  if (!hasAlignmentRoutes()) return null;
  if (!data && !isError)
    return (
      <Box sx={{ p: 4, display: "flex", justifyContent: "center" }}>
        <CircularProgress size={24} />
      </Box>
    );
  if (!data)
    return (
      <Typography
        typography="s2"
        color="error.main"
        sx={{ p: 3, cursor: "pointer" }}
        onClick={() => refetch()}
      >
        Couldn&apos;t load agreement · Try again
      </Typography>
    );
  const sources = data?.sources ?? [];
  const report = agreementReportForView(data?.report ?? null);
  const pairs = agreementPairsForView(data?.pairs ?? []);
  const name = evalData?.name ?? "";
  const improveMode = data?.improvement?.mode ?? data?.improve_mode ?? null;
  const panelReport =
    report && data?.improvement?.judge_model
      ? {
          ...report,
          judge_model: data.improvement.judge_model,
        }
      : report;
  const compareReport =
    panelReport && !panelReport.labelled_rows && pairs.length > 0
      ? {
          ...panelReport,
          labelled_rows: pairs.map((p) => p.row_id),
        }
      : panelReport;
  return (
    <Stack
      direction={{ xs: "column", lg: "row" }}
      gap={2.5}
      sx={{ p: 2 }}
      data-testid="w7-agreement-tab"
    >
      <Stack gap={2} sx={{ width: { lg: 300 }, flex: "0 0 auto" }}>
        <Section variant="panel" title="Human labels">
          {sources.length ? (
            <List dense disablePadding data-testid="w7-sources">
              {sources.map((s) => (
                <ListItemButton
                  key={s.key}
                  selected={s.key === report?.source_key}
                  onClick={() => setSourceKey(s.key)}
                  sx={{ borderRadius: 1, mb: 0.5 }}
                >
                  <Typography typography="s2" data-testid="w7-source-line">
                    {sourceLine(s)}
                  </Typography>
                </ListItemButton>
              ))}
            </List>
          ) : (
            <Typography typography="s2" color="text.secondary">
              No row of {name || "this eval"} has a reviewer&apos;s label yet.
              Label rows in a dataset review queue, or give feedback on a
              run&apos;s scores, and they show here.
            </Typography>
          )}
        </Section>
        <CheckedVersions templateId={templateId} />
      </Stack>
      {report ? (
        <Stack gap={2} sx={{ flex: 1, minWidth: 0 }}>
          <SourceReport report={report} pairs={pairs} />
          {!report.numeric ? (
            <>
              <DisagreementsTable
                source={report.source}
                items={report.disagreements}
              />
              <ComparePanel
                key={`cmp-${report.source_key}`}
                templateId={templateId}
                report={compareReport}
              />
              <ImproveJudgePanel
                key={report.source_key}
                templateId={templateId}
                templateName={name}
                mode={data?.improvement?.mode ?? data?.improve_mode ?? null}
                editableCopy={data?.editable_copy ?? null}
                report={panelReport}
              />
              <TrainJudgePanel
                key={`train-${report.source_key}`}
                templateId={templateId}
                templateName={name}
                mode={improveMode}
                editableCopy={data?.editable_copy ?? null}
                report={panelReport}
              />
              <ConfidencePanel templateId={templateId} />
            </>
          ) : null}
        </Stack>
      ) : null}
    </Stack>
  );
};

const AgreementTab = (props) =>
  isSurfaceShown("evals.agreementTools") ? (
    <AdvancedAgreementTab {...props} />
  ) : (
    <StoredAgreement key={props.templateId} templateId={props.templateId} />
  );

Object.defineProperty(AgreementTab, "ready", {
  get: () => hasAlignmentRoutes() && isSurfaceShown("evals.agreement"),
});

AgreementTab.propTypes = {
  templateId: PropTypes.string,
  evalData: PropTypes.object,
};
AdvancedAgreementTab.propTypes = AgreementTab.propTypes;

export default AgreementTab;
