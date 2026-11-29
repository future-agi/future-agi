import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Box,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Typography,
  Popover,
  Link,
  Stack,
} from "@mui/material";
import Section from "src/components/section";
import MetricStrip from "src/components/metric-strip";
import { LoadingScreen } from "src/components/loading-screen";
import { useQueueAgreement } from "src/api/annotation-queues/annotation-queues";
import { paths } from "src/routes/paths";
import Iconify from "src/components/iconify";
import { shortId } from "../constants";
import { WORKSPACE_MODES } from "../annotate/annotation-view-mode";

function getAgreementColor(pct) {
  if (pct === null || pct === undefined) return "text.secondary";
  if (pct >= 0.8) return "success.main";
  if (pct >= 0.6) return "warning.main";
  return "error.main";
}

function formatPct(val) {
  if (val === null || val === undefined) return "N/A";
  return `${(val * 100).toFixed(1)}%`;
}

export default function QueueAgreementTab({
  queueId,
  queue,
  canViewSubmissions = false,
}) {
  const navigate = useNavigate();
  const { data: agreement, isLoading } = useQueueAgreement(queueId);
  const [selection, setSelection] = useState(null);
  const resultsRef = useRef(null);
  const selectedLabel =
    selection?.queueId === queueId
      ? agreement?.labels?.[selection.labelId]
      : null;
  const hasSelectedItems =
    selectedLabel?.disagreement_count > 0 &&
    selectedLabel?.disagreement_items?.length > 0;
  const popoverOpen = Boolean(selection && hasSelectedItems);

  useEffect(() => {
    if (selection && !hasSelectedItems) {
      setSelection(null);
      // The count button may have disappeared; return focus to surviving results.
      resultsRef.current?.focus();
    }
  }, [selection, hasSelectedItems]);

  const handleOpenPopover = (event, labelId) => {
    setSelection({ anchorEl: event.currentTarget, labelId, queueId });
  };

  const handleClosePopover = () => setSelection(null);

  if (isLoading) {
    return <LoadingScreen variant="orbit" sx={{ minHeight: "50vh" }} />;
  }

  if (!agreement) return null;

  const { overall_agreement, labels, annotator_pairs, judge_vs_human } =
    agreement;
  const overallAgreement = overall_agreement;
  const labelEntries = Object.entries(labels || {});
  const pairs = annotator_pairs || [];

  return (
    <Box
      ref={resultsRef}
      role="region"
      aria-label="Agreement results"
      tabIndex={-1}
      sx={{ p: 3 }}
    >
      {/* Overall Agreement */}
      <Section variant="panel" sx={{ mb: 3 }}>
        <Box sx={{ textAlign: "center" }}>
          <Typography variant="caption" color="text.secondary">
            Overall Agreement
          </Typography>
          <Typography variant="h2" color={getAgreementColor(overallAgreement)}>
            {formatPct(overallAgreement)}
          </Typography>
          {overallAgreement == null && (
            <Typography variant="body2" color="text.secondary">
              Need at least 2 annotators per item to calculate agreement
            </Typography>
          )}
        </Box>
      </Section>

      {/* Per-Label Agreement */}
      {labelEntries.length > 0 && (
        <Box sx={{ mb: 3 }}>
          <Typography variant="subtitle2" sx={{ mb: 1 }}>
            Per-Label Agreement
          </Typography>
          <TableContainer>
            <Table size="small" sx={{ tableLayout: "fixed" }}>
              <TableHead>
                <TableRow>
                  <TableCell sx={{ width: "32%" }}>Label</TableCell>
                  <TableCell>Type</TableCell>
                  <TableCell
                    sx={{ fontVariantNumeric: "tabular-nums" }}
                    align="right"
                  >
                    Agreement
                  </TableCell>
                  <TableCell
                    sx={{ fontVariantNumeric: "tabular-nums" }}
                    align="right"
                  >
                    Cohen&apos;s Kappa
                  </TableCell>
                  <TableCell
                    sx={{ fontVariantNumeric: "tabular-nums" }}
                    align="right"
                  >
                    Disagreements
                  </TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {labelEntries.map(([id, label]) => (
                  <TableRow key={id}>
                    <TableCell
                      title={label.label_name}
                      sx={{ overflowWrap: "anywhere" }}
                    >
                      {label.label_name}
                    </TableCell>
                    <TableCell>
                      <Typography variant="caption">
                        {label.label_type}
                      </Typography>
                    </TableCell>
                    <TableCell
                      sx={{ fontVariantNumeric: "tabular-nums" }}
                      align="right"
                    >
                      <Typography
                        color={getAgreementColor(label.agreement_pct)}
                        fontWeight="fontWeightSemiBold"
                      >
                        {formatPct(label.agreement_pct)}
                      </Typography>
                    </TableCell>
                    <TableCell
                      sx={{ fontVariantNumeric: "tabular-nums" }}
                      align="right"
                    >
                      {label.cohens_kappa != null
                        ? label.cohens_kappa.toFixed(3)
                        : "—"}
                    </TableCell>
                    <TableCell
                      sx={{ fontVariantNumeric: "tabular-nums" }}
                      align="right"
                    >
                      {label.disagreement_count > 0 ? (
                        <Link
                          id={`disagreement-trigger-${id}`}
                          component="button"
                          variant="body2"
                          onClick={(e) => handleOpenPopover(e, id)}
                          aria-label={`${label.disagreement_count} disagreements for ${label.label_name}`}
                          aria-haspopup="dialog"
                          aria-expanded={
                            popoverOpen && selection.labelId === id
                              ? "true"
                              : "false"
                          }
                          aria-controls={
                            popoverOpen && selection.labelId === id
                              ? "disagreement-popover"
                              : undefined
                          }
                          sx={{
                            fontWeight: "fontWeightSemiBold",
                            color: "primary.main",
                            textDecoration: "underline",
                            "&:hover": {
                              color: "primary.dark",
                            },
                          }}
                        >
                          {label.disagreement_count}
                        </Link>
                      ) : (
                        label.disagreement_count ?? 0
                      )}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </TableContainer>
        </Box>
      )}

      {/* Annotator Pairs */}
      {pairs.length > 0 && (
        <Box>
          <Typography variant="subtitle2" sx={{ mb: 1 }}>
            Annotator Pair Agreement
          </Typography>
          <TableContainer>
            <Table size="small">
              <TableHead>
                <TableRow>
                  <TableCell>Annotator 1</TableCell>
                  <TableCell>Annotator 2</TableCell>
                  <TableCell
                    sx={{ fontVariantNumeric: "tabular-nums" }}
                    align="right"
                  >
                    Agreement
                  </TableCell>
                  <TableCell
                    sx={{ fontVariantNumeric: "tabular-nums" }}
                    align="right"
                  >
                    Comparisons
                  </TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {pairs.map((pair, i) => (
                  <TableRow key={i}>
                    <TableCell>{pair.annotator_1_id}</TableCell>
                    <TableCell>{pair.annotator_2_id}</TableCell>
                    <TableCell
                      sx={{ fontVariantNumeric: "tabular-nums" }}
                      align="right"
                    >
                      <Typography
                        color={getAgreementColor(pair.agreement_pct)}
                        fontWeight="fontWeightSemiBold"
                      >
                        {formatPct(pair.agreement_pct)}
                      </Typography>
                    </TableCell>
                    <TableCell
                      sx={{ fontVariantNumeric: "tabular-nums" }}
                      align="right"
                    >
                      {pair.total_comparisons ?? 0}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </TableContainer>
        </Box>
      )}

      {/* Judge vs Human Agreement */}
      {judge_vs_human && (!queue || queue.custom_eval_config) ? (
        <Box>
          <Typography variant="subtitle2" sx={{ mb: 1 }}>
            Judge vs Human Agreement
          </Typography>
          <Typography variant="caption" color="text.secondary">
            Evaluator: {judge_vs_human.evaluator_name}
          </Typography>

          {/* Overall */}
          <MetricStrip
            sx={{ my: 2 }}
            items={[
              {
                label: "Overall Judge-Human Agreement",
                value: formatPct(
                  judge_vs_human.accuracy ?? judge_vs_human.overall_agreement,
                ),
              },
              {
                label: "Comparable item-label pairs",
                value: judge_vs_human.n ?? judge_vs_human.total_comparisons,
              },
              {
                label: "Raw Cohen’s kappa",
                value: judge_vs_human.kappa?.toFixed(3) ?? "Not defined",
              },
            ]}
          />
          {Object.entries(judge_vs_human.excluded || {}).some(
            ([, count]) => count > 0,
          ) && (
            <Box sx={{ mb: 2 }}>
              <Typography variant="subtitle2">Excluded comparisons</Typography>
              {Object.entries(judge_vs_human.excluded)
                .filter(([, count]) => count > 0)
                .map(([reason, count]) => (
                  <Typography key={reason} variant="body2">
                    {reason.replaceAll("_", " ")}: {count}
                  </Typography>
                ))}
            </Box>
          )}
          {judge_vs_human.excluded?.missing_judge > 0 && (
            <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
              Earlier results aren&apos;t included; re-run the evaluator on these
              items to compare them.
            </Typography>
          )}
          {(judge_vs_human.accuracy ?? judge_vs_human.overall_agreement) ==
            null && (
            <Typography variant="body2" color="text.secondary">
              Not enough overlapping items with both judge scores and human
              labels to calculate agreement
            </Typography>
          )}
          <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
            Exact matches against a strict majority of human labels on completed
            items. Numeric labels must use a 0–1 scale; categorical labels must
            use the evaluator’s choices (Pass/Fail for a pass/fail evaluator).
            Other scales and vocabularies are not comparable. Numeric values are
            rounded to two decimal places.
          </Typography>

          {/* Per-Label */}
          {Object.keys(judge_vs_human.labels || {}).length > 0 && (
            <TableContainer>
              <Table size="small">
                <TableHead>
                  <TableRow>
                    <TableCell>Label</TableCell>
                    <TableCell>Type</TableCell>
                    <TableCell align="right">Agreement</TableCell>
                    <TableCell align="right">Comparisons</TableCell>
                  </TableRow>
                </TableHead>
                <TableBody>
                  {Object.entries(judge_vs_human.labels).map(([id, label]) => (
                    <TableRow key={id}>
                      <TableCell>{label.label_name}</TableCell>
                      <TableCell>
                        <Typography variant="caption">
                          {label.label_type}
                        </Typography>
                      </TableCell>
                      <TableCell align="right">
                        {label.comparable === false ? (
                          <Typography
                            variant="caption"
                            color="text.secondary"
                            title="This label's type isn't comparable with the linked evaluator's output type"
                          >
                            N/A
                          </Typography>
                        ) : (
                          <Typography color="text.secondary" fontWeight={600}>
                            {formatPct(label.judge_human_agreement)}
                          </Typography>
                        )}
                      </TableCell>
                      <TableCell align="right">
                        {label.total_comparisons ?? 0}
                      </TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </TableContainer>
          )}
        </Box>
      ) : (
        <Box sx={{ mt: 2 }}>
          <Typography variant="subtitle2" sx={{ mb: 1 }}>
            Judge vs Human Agreement
          </Typography>
          {queue && queue.custom_eval_config ? (
            <Typography variant="body2" color="text.secondary">
              Only completed items with both judge scores and human labels can
              be compared. The queue can stay active.
            </Typography>
          ) : (
            <Typography variant="body2" color="text.secondary">
              Link an evaluator to this queue to compare judge scores against
              human labels.
            </Typography>
          )}
        </Box>
      )}
      <Popover
        open={popoverOpen}
        anchorEl={popoverOpen ? selection.anchorEl : null}
        disableRestoreFocus={Boolean(selection && !hasSelectedItems)}
        onClose={handleClosePopover}
        anchorOrigin={{
          vertical: "bottom",
          horizontal: "right",
        }}
        transformOrigin={{
          vertical: "top",
          horizontal: "right",
        }}
        PaperProps={{
          id: "disagreement-popover",
          role: "dialog",
          "aria-modal": true,
          "aria-labelledby": "disagreement-popover-title",
          sx: {
            p: 2,
            width: 240,
            maxHeight: 300,
            display: "flex",
            flexDirection: "column",
            boxShadow: (theme) => theme.shadows[8],
          },
        }}
      >
        {selectedLabel && (
          <>
            <Typography
              id="disagreement-popover-title"
              variant="subtitle2"
              title={selectedLabel.label_name}
              sx={{
                mb: 1.5,
                fontWeight: "fontWeightSemiBold",
                overflowWrap: "anywhere",
                flexShrink: 0,
                display: "-webkit-box",
                WebkitBoxOrient: "vertical",
                WebkitLineClamp: 3,
                overflow: "hidden",
              }}
            >
              Disagreed Items: {selectedLabel.label_name}
            </Typography>
            <Stack spacing={1} sx={{ overflowY: "auto", flexGrow: 1 }}>
              {(selectedLabel.disagreement_items ?? []).map((itemId) => (
                <Link
                  key={itemId}
                  component="button"
                  variant="body2"
                  onClick={() => {
                    // Conflicting answers are only shown side by side in
                    // review mode, so anyone who can view submissions opens
                    // the item there; annotator-only members annotate.
                    const mode = canViewSubmissions
                      ? WORKSPACE_MODES.REVIEW
                      : WORKSPACE_MODES.ANNOTATE;
                    navigate(
                      `${paths.dashboard.annotations.annotate(queueId)}?itemId=${itemId}&mode=${mode}`,
                    );
                    handleClosePopover();
                  }}
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    textAlign: "left",
                    py: 0.5,
                    px: 1,
                    borderRadius: 0.5,
                    width: "100%",
                    textDecoration: "none",
                    color: "primary.main",
                    "&:hover": {
                      backgroundColor: "action.hover",
                      textDecoration: "underline",
                    },
                  }}
                >
                  <span>Item #{shortId(itemId)}</span>
                  <Iconify icon="eva:arrow-ios-forward-fill" width={16} />
                </Link>
              ))}
            </Stack>
            {selectedLabel.disagreement_count >
              (selectedLabel.disagreement_items ?? []).length && (
              <Typography
                variant="caption"
                color="text.secondary"
                sx={{ mt: 1.5, display: "block", textAlign: "center" }}
              >
                +{" "}
                {selectedLabel.disagreement_count -
                  (selectedLabel.disagreement_items ?? []).length}{" "}
                more disagreements
              </Typography>
            )}
          </>
        )}
      </Popover>
    </Box>
  );
}

QueueAgreementTab.propTypes = {
  queueId: PropTypes.string.isRequired,
  queue: PropTypes.shape({
    custom_eval_config: PropTypes.string,
    status: PropTypes.string,
  }),
  canViewSubmissions: PropTypes.bool,
};
