# OME-28 fold onto F25: proof

Branch `fa/f25-fold-o28`. Base arm: F25 `3ce446cda471991d46c3815a36017697c66fde3b`. Tip arm: `8bfe2927ab8db847a7d4b2d00050cd59a4130692` (the two ts-patches on top of the resolution commits). This file is committed after the tip it measures, and it changes no code.

## Vitest, one file per run, at most two runs at a time

Scope: every `*.test.*` file under `frontend/src/components/traceDetail/`, `frontend/src/sections/projects/LLMTracing/`, `frontend/src/sections/tasks/`, `frontend/src/sections/common/EvalsTasks/` and `frontend/src/utils/`. Every other changed file is outside vitest: docs, e2e flows, and the `futureagi/tracer` backend files. Command per file, from `frontend/`: `node node_modules/.bin/vitest run <file> --reporter=json --maxWorkers=1` with `TZ=UTC`. Dependencies came from `yarn install --frozen-lockfile` (yarn 1.22.22) on Node 22.11.0, which has full ICU 75.1. The runner is in `vproof.py.txt`.

| arm           | files | tests | passed | failed | load/collect errors | 0-test files |
| ------------- | ----- | ----- | ------ | ------ | ------------------- | ------------ |
| base 3ce446cd | 398   | 5309  | 5309   | 0      | 0                   | 0            |
| tip 8bfe2927  | 444   | 5635  | 5635   | 0      | 0                   | 0            |

- NEW failures at the tip (by test id): **none** (0).
- Files whose count drops more than 10% below base: **none** (0). No file loses tests. The 46 files new at the tip are OME-28's tests, plus `TraceSpanGrid.phoneTimestamp.test.jsx` from ts-patch 0001.
- Phone timestamp tests (`TraceSpanGrid.phoneTimestamp.test.jsx`): 22/22 pass at the tip. That includes the Pacific/Chatham case, which needs full ICU; this Node has it.

### Per-file counts (total / passed / failed)

| file                                                                                              | base 3ce446cd | tip 8bfe2927  |
| ------------------------------------------------------------------------------------------------- | ------------- | ------------- |
| src/components/traceDetail/**tests**/AddTagsPopover.test.jsx                                      | 3 / 3 / 0     | 3 / 3 / 0     |
| src/components/traceDetail/**tests**/BreakdownRow.test.jsx                                        | 10 / 10 / 0   | 11 / 11 / 0   |
| src/components/traceDetail/**tests**/ChatMessageView.anthropic.test.js                            | 10 / 10 / 0   | 10 / 10 / 0   |
| src/components/traceDetail/**tests**/ChatMessageView.imageParts.test.js                           | 4 / 4 / 0     | 4 / 4 / 0     |
| src/components/traceDetail/**tests**/ChatMessageView.mediaReference.test.jsx                      | 9 / 9 / 0     | 9 / 9 / 0     |
| src/components/traceDetail/**tests**/ChatMessageView.recordedMessages.test.js                     | 36 / 36 / 0   | 36 / 36 / 0   |
| src/components/traceDetail/**tests**/DeleteTracesDialog.test.jsx                                  | 4 / 4 / 0     | 4 / 4 / 0     |
| src/components/traceDetail/**tests**/DrawerHeader.phoneWidth.test.jsx                             | 5 / 5 / 0     | 5 / 5 / 0     |
| src/components/traceDetail/**tests**/DrawerHeader.share.test.jsx                                  | 2 / 2 / 0     | 2 / 2 / 0     |
| src/components/traceDetail/**tests**/DrawerHeader.shortcuts.test.jsx                              | 11 / 11 / 0   | 11 / 11 / 0   |
| src/components/traceDetail/**tests**/DrawerHeader.traceId.test.jsx                                | -             | 3 / 3 / 0     |
| src/components/traceDetail/**tests**/DrawerToolbar.createTab.test.jsx                             | 5 / 5 / 0     | 5 / 5 / 0     |
| src/components/traceDetail/**tests**/DrawerToolbar.phoneWidth.test.jsx                            | 2 / 2 / 0     | 2 / 2 / 0     |
| src/components/traceDetail/**tests**/EvalRollupBreakdown.insets.test.jsx                          | -             | 1 / 1 / 0     |
| src/components/traceDetail/**tests**/EvalRollupBreakdown.toggleLabel.test.jsx                     | -             | 4 / 4 / 0     |
| src/components/traceDetail/**tests**/EvalRollupBreakdown.viewSpan.test.jsx                        | -             | 4 / 4 / 0     |
| src/components/traceDetail/**tests**/EvalRollupSection.countReason.test.jsx                       | -             | 10 / 10 / 0   |
| src/components/traceDetail/**tests**/EvalTargetGlyph.word.test.jsx                                | -             | 7 / 7 / 0     |
| src/components/traceDetail/**tests**/EvalsTabView.copyFeedback.test.jsx                           | -             | 2 / 2 / 0     |
| src/components/traceDetail/**tests**/EvalsTabView.errorLocalization.test.jsx                      | 2 / 2 / 0     | 2 / 2 / 0     |
| src/components/traceDetail/**tests**/EvalsTabView.explanationPanel.test.jsx                       | -             | 9 / 9 / 0     |
| src/components/traceDetail/**tests**/EvalsTabView.falcon-capability.test.jsx                      | 5 / 5 / 0     | 5 / 5 / 0     |
| src/components/traceDetail/**tests**/EvalsTabView.gridFit.test.jsx                                | -             | 5 / 5 / 0     |
| src/components/traceDetail/**tests**/EvalsTabView.judgedBy.test.jsx                               | -             | 3 / 3 / 0     |
| src/components/traceDetail/**tests**/EvalsTabView.layout.test.jsx                                 | 4 / 4 / 0     | 5 / 5 / 0     |
| src/components/traceDetail/**tests**/EvalsTabView.oneScroller.test.jsx                            | -             | 2 / 2 / 0     |
| src/components/traceDetail/**tests**/EvalsTabView.phone-width.test.jsx                            | 2 / 2 / 0     | 2 / 2 / 0     |
| src/components/traceDetail/**tests**/EvalsTabView.phoneStack.test.jsx                             | -             | 4 / 4 / 0     |
| src/components/traceDetail/**tests**/EvalsTabView.runTimeFit.test.jsx                             | -             | 3 / 3 / 0     |
| src/components/traceDetail/**tests**/EvalsTabView.runTimeWidth.test.jsx                           | -             | 4 / 4 / 0     |
| src/components/traceDetail/**tests**/EvalsTabView.spanWrap.test.jsx                               | -             | 11 / 11 / 0   |
| src/components/traceDetail/**tests**/EvalsTabView.test.jsx                                        | 3 / 3 / 0     | 3 / 3 / 0     |
| src/components/traceDetail/**tests**/EvalsTabView.viewSpanInView.test.jsx                         | -             | 7 / 7 / 0     |
| src/components/traceDetail/**tests**/MediaReference.playback.test.jsx                             | 11 / 11 / 0   | 11 / 11 / 0   |
| src/components/traceDetail/**tests**/MediaReference.refresh.test.jsx                              | 2 / 2 / 0     | 2 / 2 / 0     |
| src/components/traceDetail/**tests**/SaveViewDialog.test.jsx                                      | 6 / 6 / 0     | 6 / 6 / 0     |
| src/components/traceDetail/**tests**/SmartPreview.adversarial.test.jsx                            | 20 / 20 / 0   | 20 / 20 / 0   |
| src/components/traceDetail/**tests**/SmartPreview.flattenedMessages.test.js                       | 1 / 1 / 0     | 1 / 1 / 0     |
| src/components/traceDetail/**tests**/SmartPreview.malformed.test.jsx                              | 366 / 366 / 0 | 366 / 366 / 0 |
| src/components/traceDetail/**tests**/SmartPreview.output.test.jsx                                 | 63 / 63 / 0   | 63 / 63 / 0   |
| src/components/traceDetail/**tests**/SmartPreview.plainPrompt.test.js                             | 5 / 5 / 0     | 5 / 5 / 0     |
| src/components/traceDetail/**tests**/SmartPreview.recordedMessages.test.js                        | 21 / 21 / 0   | 21 / 21 / 0   |
| src/components/traceDetail/**tests**/SmartPreview.roles.test.jsx                                  | 56 / 56 / 0   | 56 / 56 / 0   |
| src/components/traceDetail/**tests**/SpanDetailPane.annotations.test.jsx                          | 1 / 1 / 0     | 1 / 1 / 0     |
| src/components/traceDetail/**tests**/SpanDetailPane.attributeWrapping.test.jsx                    | -             | 4 / 4 / 0     |
| src/components/traceDetail/**tests**/SpanDetailPane.cacheReasoning.test.jsx                       | 5 / 5 / 0     | 5 / 5 / 0     |
| src/components/traceDetail/**tests**/SpanDetailPane.evals.test.jsx                                | 4 / 4 / 0     | 6 / 6 / 0     |
| src/components/traceDetail/**tests**/SpanDetailPane.evalsPhoneScroll.test.jsx                     | -             | 2 / 2 / 0     |
| src/components/traceDetail/**tests**/SpanDetailPane.logViewKeyboard.test.jsx                      | 1 / 1 / 0     | 1 / 1 / 0     |
| src/components/traceDetail/**tests**/SpanDetailPane.narrowLayout.test.jsx                         | 5 / 5 / 0     | 5 / 5 / 0     |
| src/components/traceDetail/**tests**/SpanDetailPane.phoneCardHeader.test.jsx                      | 5 / 5 / 0     | 5 / 5 / 0     |
| src/components/traceDetail/**tests**/SpanDetailPane.phoneChips.test.jsx                           | 2 / 2 / 0     | 3 / 3 / 0     |
| src/components/traceDetail/**tests**/SpanDetailPane.phoneRaw.test.jsx                             | 3 / 3 / 0     | 3 / 3 / 0     |
| src/components/traceDetail/**tests**/SpanDetailPane.readOnly.test.jsx                             | 3 / 3 / 0     | 3 / 3 / 0     |
| src/components/traceDetail/**tests**/SpanDetailPane.readOnlyAnnotations.test.jsx                  | 8 / 8 / 0     | 8 / 8 / 0     |
| src/components/traceDetail/**tests**/SpanDetailPane.rolledUpUsage.test.jsx                        | -             | 8 / 8 / 0     |
| src/components/traceDetail/**tests**/SpanDetailPane.searchHighlights.test.jsx                     | 4 / 4 / 0     | 4 / 4 / 0     |
| src/components/traceDetail/**tests**/SpanDetailPane.timestamps.test.jsx                           | -             | 3 / 3 / 0     |
| src/components/traceDetail/**tests**/SpanTreeTimeline.evalVerdicts.test.jsx                       | 4 / 4 / 0     | 4 / 4 / 0     |
| src/components/traceDetail/**tests**/SpanTreeTimeline.test.jsx                                    | 11 / 11 / 0   | 11 / 11 / 0   |
| src/components/traceDetail/**tests**/TraceDetailDrawerV2.bookmark.test.jsx                        | 5 / 5 / 0     | 5 / 5 / 0     |
| src/components/traceDetail/**tests**/TraceDetailDrawerV2.compare.test.jsx                         | 7 / 7 / 0     | 7 / 7 / 0     |
| src/components/traceDetail/**tests**/TraceDetailDrawerV2.displayPanel.test.jsx                    | 5 / 5 / 0     | 5 / 5 / 0     |
| src/components/traceDetail/**tests**/TraceDetailDrawerV2.filter-panel.test.jsx                    | 1 / 1 / 0     | 1 / 1 / 0     |
| src/components/traceDetail/**tests**/TraceDetailDrawerV2.filteredSelection.test.jsx               | 3 / 3 / 0     | 3 / 3 / 0     |
| src/components/traceDetail/**tests**/TraceDetailDrawerV2.hiddenSpans.test.jsx                     | 5 / 5 / 0     | 5 / 5 / 0     |
| src/components/traceDetail/**tests**/TraceDetailDrawerV2.imagineReturn.test.jsx                   | 6 / 6 / 0     | 6 / 6 / 0     |
| src/components/traceDetail/**tests**/TraceDetailDrawerV2.loadedFind.regressions.test.jsx          | 8 / 8 / 0     | 8 / 8 / 0     |
| src/components/traceDetail/**tests**/TraceDetailDrawerV2.loadedFind.test.jsx                      | 7 / 7 / 0     | 7 / 7 / 0     |
| src/components/traceDetail/**tests**/TraceDetailDrawerV2.observeComments.test.jsx                 | 3 / 3 / 0     | 3 / 3 / 0     |
| src/components/traceDetail/**tests**/TraceDetailDrawerV2.open-in-new-tab.test.jsx                 | 3 / 3 / 0     | 3 / 3 / 0     |
| src/components/traceDetail/**tests**/TraceDetailDrawerV2.openNewTab.test.jsx                      | 2 / 2 / 0     | 2 / 2 / 0     |
| src/components/traceDetail/**tests**/TraceDetailDrawerV2.phoneOnePane.test.jsx                    | 10 / 10 / 0   | 10 / 10 / 0   |
| src/components/traceDetail/**tests**/TraceDetailDrawerV2.phoneWidth.test.jsx                      | 2 / 2 / 0     | 2 / 2 / 0     |
| src/components/traceDetail/**tests**/TraceDetailDrawerV2.pinned-span.test.jsx                     | 3 / 3 / 0     | 3 / 3 / 0     |
| src/components/traceDetail/**tests**/TraceDetailDrawerV2.readOnly.test.jsx                        | 5 / 5 / 0     | 5 / 5 / 0     |
| src/components/traceDetail/**tests**/TraceDetailDrawerV2.rerunCompare.test.jsx                    | 5 / 5 / 0     | 5 / 5 / 0     |
| src/components/traceDetail/**tests**/TraceDetailDrawerV2.savedViews.test.jsx                      | 11 / 11 / 0   | 11 / 11 / 0   |
| src/components/traceDetail/**tests**/TraceDetailDrawerV2.storedTraceId.test.jsx                   | 4 / 4 / 0     | 4 / 4 / 0     |
| src/components/traceDetail/**tests**/TraceDetailDrawerV2.summaryAnchor.test.jsx                   | -             | 4 / 4 / 0     |
| src/components/traceDetail/**tests**/TraceDetailDrawerV2.viewSwitch.test.jsx                      | 5 / 5 / 0     | 5 / 5 / 0     |
| src/components/traceDetail/**tests**/TraceLeftPanel.agentGraphSplit.test.jsx                      | 3 / 3 / 0     | 15 / 15 / 0   |
| src/components/traceDetail/**tests**/TraceLeftPanel.selectedScroll.test.jsx                       | -             | 1 / 1 / 0     |
| src/components/traceDetail/**tests**/TraceSummaryUsage.priceWords.test.jsx                        | -             | 8 / 8 / 0     |
| src/components/traceDetail/**tests**/TraceTreeV2.evalBadges.test.jsx                              | -             | 7 / 7 / 0     |
| src/components/traceDetail/**tests**/TraceTreeV2.rootName.test.jsx                                | -             | 2 / 2 / 0     |
| src/components/traceDetail/**tests**/TraceTreeV2.selectedScroll.test.jsx                          | -             | 8 / 8 / 0     |
| src/components/traceDetail/**tests**/TraceTreeV2.timing.test.jsx                                  | 12 / 12 / 0   | 12 / 12 / 0   |
| src/components/traceDetail/**tests**/addEvalsHref.test.js                                         | 2 / 2 / 0     | 2 / 2 / 0     |
| src/components/traceDetail/**tests**/buildTraceGraph.test.js                                      | 8 / 8 / 0     | 8 / 8 / 0     |
| src/components/traceDetail/**tests**/evalScores-w1.test.js                                        | 4 / 4 / 0     | 4 / 4 / 0     |
| src/components/traceDetail/**tests**/evalScores.test.js                                           | 2 / 2 / 0     | 2 / 2 / 0     |
| src/components/traceDetail/**tests**/evalVerdictLabel.test.js                                     | -             | 13 / 13 / 0   |
| src/components/traceDetail/**tests**/leftPanelSplit.test.js                                       | -             | 9 / 9 / 0     |
| src/components/traceDetail/**tests**/loadedTraceMatches.test.js                                   | 4 / 4 / 0     | 4 / 4 / 0     |
| src/components/traceDetail/**tests**/message-text.test.js                                         | 17 / 17 / 0   | 17 / 17 / 0   |
| src/components/traceDetail/**tests**/nativeCaptureCoverage.test.jsx                               | 5 / 5 / 0     | 5 / 5 / 0     |
| src/components/traceDetail/**tests**/promptFromSpan.test.js                                       | 40 / 40 / 0   | 40 / 40 / 0   |
| src/components/traceDetail/**tests**/r4AdditiveProps.test.jsx                                     | 4 / 4 / 0     | 4 / 4 / 0     |
| src/components/traceDetail/**tests**/spanMetrics.evalsAnnotationsEvents.test.jsx                  | 11 / 11 / 0   | 11 / 11 / 0   |
| src/components/traceDetail/**tests**/spanRows.keyboard.test.jsx                                   | 8 / 8 / 0     | 8 / 8 / 0     |
| src/components/traceDetail/**tests**/spanUsageRollup.test.js                                      | -             | 5 / 5 / 0     |
| src/components/traceDetail/**tests**/trace_detail_error.test.jsx                                  | 9 / 9 / 0     | 9 / 9 / 0     |
| src/sections/common/EvalsTasks/EditTaskDrawer/EditTaskDrawer.confirm-dialog.test.jsx              | 4 / 4 / 0     | 4 / 4 / 0     |
| src/sections/common/EvalsTasks/EditTaskDrawer/EditTaskDrawer.read-state.test.jsx                  | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/common/EvalsTasks/EditTaskDrawer/EditTaskDrawer.release-contract.test.jsx            | 14 / 14 / 0   | 14 / 14 / 0   |
| src/sections/common/EvalsTasks/EditTaskDrawer/EditTaskDrawer.submit-payload.test.jsx              | 6 / 6 / 0     | 6 / 6 / 0     |
| src/sections/common/EvalsTasks/EditTaskDrawer/**tests**/TaskConfirmBox.test.jsx                   | 6 / 6 / 0     | 6 / 6 / 0     |
| src/sections/common/EvalsTasks/NewTaskDrawer/**tests**/getNewTaskFilters.test.js                  | 5 / 5 / 0     | 5 / 5 / 0     |
| src/sections/common/EvalsTasks/NewTaskDrawer/**tests**/validation.run-condition.test.js           | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/common/EvalsTasks/NewTaskDrawer/**tests**/validation.test.js                         | 23 / 23 / 0   | 23 / 23 / 0   |
| src/sections/common/EvalsTasks/Renderers/RunningStatusRenderer.test.jsx                           | 5 / 5 / 0     | 5 / 5 / 0     |
| src/sections/common/EvalsTasks/TaskExecutionFields.disclosure.test.jsx                            | 6 / 6 / 0     | 6 / 6 / 0     |
| src/sections/common/EvalsTasks/TaskExecutionFields.pickers.test.jsx                               | 5 / 5 / 0     | 5 / 5 / 0     |
| src/sections/common/EvalsTasks/TaskExecutionFields.test.jsx                                       | 8 / 8 / 0     | 8 / 8 / 0     |
| src/sections/common/EvalsTasks/TaskListView.noProjects.test.jsx                                   | 5 / 5 / 0     | 5 / 5 / 0     |
| src/sections/common/EvalsTasks/TaskListView.pagination.test.jsx                                   | 5 / 5 / 0     | 5 / 5 / 0     |
| src/sections/common/EvalsTasks/TaskListView.resume.test.jsx                                       | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/common/EvalsTasks/TaskListView.viewer-reason.test.jsx                                | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/common/EvalsTasks/TaskWebhookFields.test.jsx                                         | 20 / 20 / 0   | 20 / 20 / 0   |
| src/sections/common/EvalsTasks/**tests**/TaskLogsView.skipped.test.jsx                            | 5 / 5 / 0     | 5 / 5 / 0     |
| src/sections/common/EvalsTasks/**tests**/TaskLogsView.test.jsx                                    | 30 / 30 / 0   | 33 / 33 / 0   |
| src/sections/common/EvalsTasks/**tests**/getDefaultTaskValues.test.js                             | 8 / 8 / 0     | 8 / 8 / 0     |
| src/sections/common/EvalsTasks/**tests**/warningTypes.test.js                                     | 8 / 8 / 0     | 8 / 8 / 0     |
| src/sections/common/EvalsTasks/task_detail_read.test.js                                           | 8 / 8 / 0     | 8 / 8 / 0     |
| src/sections/common/EvalsTasks/task_list_read.test.js                                             | 4 / 4 / 0     | 4 / 4 / 0     |
| src/sections/common/EvalsTasks/task_log_read.test.js                                              | 6 / 6 / 0     | 6 / 6 / 0     |
| src/sections/common/EvalsTasks/useGetTaskData.test.jsx                                            | 2 / 2 / 0     | 2 / 2 / 0     |
| src/sections/common/EvalsTasks/use_task_eval_attribute_inventory.test.jsx                         | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/projects/LLMTracing/GraphSection/**tests**/AgentGraph.diffOverlay.test.jsx           | 14 / 14 / 0   | 14 / 14 / 0   |
| src/sections/projects/LLMTracing/GraphSection/**tests**/AgentGraph.panelFit.test.jsx              | -             | 12 / 12 / 0   |
| src/sections/projects/LLMTracing/GraphSection/**tests**/AgentGraph.readableStart.test.jsx         | 10 / 10 / 0   | 10 / 10 / 0   |
| src/sections/projects/LLMTracing/GraphSection/**tests**/AgentGraph.shortLabel.test.jsx            | -             | 7 / 7 / 0     |
| src/sections/projects/LLMTracing/GraphSection/**tests**/AgentGraph.startViewport.test.jsx         | -             | 10 / 10 / 0   |
| src/sections/projects/LLMTracing/GraphSection/**tests**/AgentGraph.test.jsx                       | 113 / 113 / 0 | 113 / 113 / 0 |
| src/sections/projects/LLMTracing/GraphSection/**tests**/AgentGraph.zoomControls.test.jsx          | 2 / 2 / 0     | 2 / 2 / 0     |
| src/sections/projects/LLMTracing/GraphSection/**tests**/AgentPath.test.jsx                        | 4 / 4 / 0     | 4 / 4 / 0     |
| src/sections/projects/LLMTracing/GraphSection/**tests**/AgentPath.viewport.test.jsx               | 4 / 4 / 0     | 4 / 4 / 0     |
| src/sections/projects/LLMTracing/GraphSection/**tests**/GraphSection.test.jsx                     | 14 / 14 / 0   | 14 / 14 / 0   |
| src/sections/projects/LLMTracing/GraphSection/**tests**/LeftControl.score-eval.test.jsx           | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/projects/LLMTracing/GraphSection/**tests**/PrimaryGraph.metric-picker-order.test.jsx | 10 / 10 / 0   | 10 / 10 / 0   |
| src/sections/projects/LLMTracing/GraphSection/**tests**/PrimaryGraph.test.jsx                     | 59 / 59 / 0   | 59 / 59 / 0   |
| src/sections/projects/LLMTracing/GraphSection/**tests**/PrimaryGraph.timestamps.test.js           | 16 / 16 / 0   | 16 / 16 / 0   |
| src/sections/projects/LLMTracing/GraphSection/**tests**/agentPathUtils.test.js                    | 11 / 11 / 0   | 11 / 11 / 0   |
| src/sections/projects/LLMTracing/GraphSection/**tests**/graphFilterUtils.test.js                  | 62 / 62 / 0   | 62 / 62 / 0   |
| src/sections/projects/LLMTracing/InstantEval/**tests**/instantEvalAnswers.test.js                 | 2 / 2 / 0     | 2 / 2 / 0     |
| src/sections/projects/LLMTracing/InstantEval/**tests**/instantEvalPayloads.test.js                | 14 / 14 / 0   | 14 / 14 / 0   |
| src/sections/projects/LLMTracing/InstantEval/**tests**/instantEvalUnits.test.js                   | 5 / 5 / 0     | 5 / 5 / 0     |
| src/sections/projects/LLMTracing/InstantEval/**tests**/keepAnswering.test.jsx                     | 5 / 5 / 0     | 5 / 5 / 0     |
| src/sections/projects/LLMTracing/InstantEval/**tests**/results.test.js                            | 4 / 4 / 0     | 4 / 4 / 0     |
| src/sections/projects/LLMTracing/InstantEval/**tests**/toolbarActions.test.jsx                    | 14 / 14 / 0   | 14 / 14 / 0   |
| src/sections/projects/LLMTracing/InstantEval/**tests**/uniqueQuestionDrafts.test.js               | 4 / 4 / 0     | 4 / 4 / 0     |
| src/sections/projects/LLMTracing/InstantEval/**tests**/useInstantEval.test.js                     | 35 / 35 / 0   | 35 / 35 / 0   |
| src/sections/projects/LLMTracing/InstantEval/**tests**/useJevAvailability.keyCheck.test.js        | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/projects/LLMTracing/InstantEval/**tests**/useJevAvailability.test.js                 | 4 / 4 / 0     | 4 / 4 / 0     |
| src/sections/projects/LLMTracing/InstantEval/page/**tests**/AskComposer.noIds.test.jsx            | 4 / 4 / 0     | 4 / 4 / 0     |
| src/sections/projects/LLMTracing/InstantEval/page/**tests**/AskPage.busyRuns.test.jsx             | 2 / 2 / 0     | 2 / 2 / 0     |
| src/sections/projects/LLMTracing/InstantEval/page/**tests**/AskPage.test.jsx                      | 103 / 103 / 0 | 103 / 103 / 0 |
| src/sections/projects/LLMTracing/InstantEval/page/**tests**/AskRail.cardControls.test.jsx         | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/projects/LLMTracing/InstantEval/page/**tests**/AskRail.test.jsx                      | 12 / 12 / 0   | 12 / 12 / 0   |
| src/sections/projects/LLMTracing/InstantEval/page/**tests**/AskRunView.integration.test.jsx       | 16 / 16 / 0   | 16 / 16 / 0   |
| src/sections/projects/LLMTracing/InstantEval/page/**tests**/askPageHelpers.test.js                | 37 / 37 / 0   | 37 / 37 / 0   |
| src/sections/projects/LLMTracing/InstantEval/page/**tests**/askRowsTable.test.jsx                 | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/projects/LLMTracing/InstantEval/page/**tests**/askRunCosts.test.jsx                  | 4 / 4 / 0     | 4 / 4 / 0     |
| src/sections/projects/LLMTracing/InstantEval/page/**tests**/askRunNarrow.test.jsx                 | 2 / 2 / 0     | 2 / 2 / 0     |
| src/sections/projects/LLMTracing/InstantEval/page/**tests**/askUsersTable.test.jsx                | 7 / 7 / 0     | 7 / 7 / 0     |
| src/sections/projects/LLMTracing/InstantEval/page/**tests**/askViewer.test.jsx                    | 5 / 5 / 0     | 5 / 5 / 0     |
| src/sections/projects/LLMTracing/InstantEval/page/**tests**/useAskRows.test.js                    | 11 / 11 / 0   | 11 / 11 / 0   |
| src/sections/projects/LLMTracing/InstantEval/page/**tests**/useAskRun.test.js                     | 12 / 12 / 0   | 12 / 12 / 0   |
| src/sections/projects/LLMTracing/InstantEval/page/viz/**tests**/AskViz.test.jsx                   | 28 / 28 / 0   | 28 / 28 / 0   |
| src/sections/projects/LLMTracing/InstantEval/page/viz/**tests**/askHeatmapReadMore.test.jsx       | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/projects/LLMTracing/InstantEval/page/viz/**tests**/askReal100k.test.jsx              | 11 / 11 / 0   | 11 / 11 / 0   |
| src/sections/projects/LLMTracing/InstantEval/page/viz/**tests**/askRealRun.test.js                | 4 / 4 / 0     | 4 / 4 / 0     |
| src/sections/projects/LLMTracing/InstantEval/page/viz/**tests**/askScale.test.jsx                 | 22 / 22 / 0   | 22 / 22 / 0   |
| src/sections/projects/LLMTracing/InstantEval/page/viz/**tests**/askUsers.test.jsx                 | 6 / 6 / 0     | 6 / 6 / 0     |
| src/sections/projects/LLMTracing/InstantEval/page/viz/**tests**/askViz.test.js                    | 54 / 54 / 0   | 54 / 54 / 0   |
| src/sections/projects/LLMTracing/InstantEval/page/viz/**tests**/heatmapRange.test.jsx             | 7 / 7 / 0     | 7 / 7 / 0     |
| src/sections/projects/LLMTracing/InstantEval/page/viz/**tests**/timelineDst.test.js               | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/projects/LLMTracing/Renderers/**tests**/CustomTraceRenderer.tags.test.jsx            | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/projects/LLMTracing/Renderers/**tests**/CustomTraceRenderer.tokens.test.js           | 17 / 17 / 0   | 17 / 17 / 0   |
| src/sections/projects/LLMTracing/Renderers/**tests**/DefaultCell.layout.test.jsx                  | 6 / 6 / 0     | 6 / 6 / 0     |
| src/sections/projects/LLMTracing/Renderers/**tests**/NameCell.distinct.test.jsx                   | -             | 16 / 16 / 0   |
| src/sections/projects/LLMTracing/Renderers/**tests**/NameCell.layout.test.jsx                     | 5 / 5 / 0     | 5 / 5 / 0     |
| src/sections/projects/LLMTracing/Renderers/**tests**/TagsCell.test.jsx                            | 15 / 15 / 0   | 15 / 15 / 0   |
| src/sections/projects/LLMTracing/Renderers/**tests**/TimestampCell.test.jsx                       | 4 / 4 / 0     | 4 / 4 / 0     |
| src/sections/projects/LLMTracing/Renderers/**tests**/TimestampCell.timezone.test.jsx              | 8 / 8 / 0     | 8 / 8 / 0     |
| src/sections/projects/LLMTracing/**tests**/AttributeInventoryControls.test.jsx                    | 6 / 6 / 0     | 6 / 6 / 0     |
| src/sections/projects/LLMTracing/**tests**/BulkActionsBar.test.jsx                                | 20 / 20 / 0   | 20 / 20 / 0   |
| src/sections/projects/LLMTracing/**tests**/BulkDeleteTraces.test.jsx                              | 5 / 5 / 0     | 5 / 5 / 0     |
| src/sections/projects/LLMTracing/**tests**/BulkExportButton.test.jsx                              | 5 / 5 / 0     | 5 / 5 / 0     |
| src/sections/projects/LLMTracing/**tests**/BulkExportOptions.test.jsx                             | 5 / 5 / 0     | 5 / 5 / 0     |
| src/sections/projects/LLMTracing/**tests**/BulkExportScheduleAccess.test.jsx                      | 9 / 9 / 0     | 9 / 9 / 0     |
| src/sections/projects/LLMTracing/**tests**/BulkExportSchedules.endpoint.test.jsx                  | 2 / 2 / 0     | 2 / 2 / 0     |
| src/sections/projects/LLMTracing/**tests**/BulkExportSchedules.test.jsx                           | 8 / 8 / 0     | 8 / 8 / 0     |
| src/sections/projects/LLMTracing/**tests**/BulkExportWarehouse.test.jsx                           | 5 / 5 / 0     | 5 / 5 / 0     |
| src/sections/projects/LLMTracing/**tests**/BulkExportWarehouseEdit.test.jsx                       | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/projects/LLMTracing/**tests**/CostCell.test.jsx                                      | 7 / 7 / 0     | 7 / 7 / 0     |
| src/sections/projects/LLMTracing/**tests**/CursorGridPagination.fabClearance.test.jsx             | 6 / 6 / 0     | 6 / 6 / 0     |
| src/sections/projects/LLMTracing/**tests**/CursorGridPagination.phoneWidth.test.jsx               | -             | 2 / 2 / 0     |
| src/sections/projects/LLMTracing/**tests**/CursorGridPagination.range.test.jsx                    | 8 / 8 / 0     | 8 / 8 / 0     |
| src/sections/projects/LLMTracing/**tests**/CursorGridPagination.test.jsx                          | 21 / 21 / 0   | 21 / 21 / 0   |
| src/sections/projects/LLMTracing/**tests**/CustomColumnDialog.test.jsx                            | 6 / 6 / 0     | 6 / 6 / 0     |
| src/sections/projects/LLMTracing/**tests**/DisplayPanel.settings-actions.test.jsx                 | 12 / 12 / 0   | 12 / 12 / 0   |
| src/sections/projects/LLMTracing/**tests**/DisplayPanel.test.jsx                                  | 6 / 6 / 0     | 6 / 6 / 0     |
| src/sections/projects/LLMTracing/**tests**/FilterChips.bookmarked.test.jsx                        | 4 / 4 / 0     | 4 / 4 / 0     |
| src/sections/projects/LLMTracing/**tests**/FilterChips.test.jsx                                   | 28 / 28 / 0   | 28 / 28 / 0   |
| src/sections/projects/LLMTracing/**tests**/InputOutputSearch.phoneWidth.test.jsx                  | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/projects/LLMTracing/**tests**/LLMTracingSpanDetailDrawer.refreshGrid.test.jsx        | 5 / 5 / 0     | 5 / 5 / 0     |
| src/sections/projects/LLMTracing/**tests**/LLMTracingSpanDetailDrawer.test.jsx                    | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/projects/LLMTracing/**tests**/LLMTracingTraceDetailDrawer.bookmark.test.jsx          | 2 / 2 / 0     | 2 / 2 / 0     |
| src/sections/projects/LLMTracing/**tests**/LLMTracingTraceDetailDrawer.readOnly.test.jsx          | 1 / 1 / 0     | 1 / 1 / 0     |
| src/sections/projects/LLMTracing/**tests**/LLMTracingTraceDetailDrawer.test.jsx                   | 5 / 5 / 0     | 5 / 5 / 0     |
| src/sections/projects/LLMTracing/**tests**/LLMTracingView.action-population.test.jsx              | 4 / 4 / 0     | 4 / 4 / 0     |
| src/sections/projects/LLMTracing/**tests**/LLMTracingView.agent-graph-compare.test.jsx            | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/projects/LLMTracing/**tests**/LLMTracingView.annotation-queue-select-all.test.jsx    | 5 / 5 / 0     | 5 / 5 / 0     |
| src/sections/projects/LLMTracing/**tests**/LLMTracingView.bookmarked-filter.test.jsx              | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/projects/LLMTracing/**tests**/LLMTracingView.collector-span-annotations.test.js      | 10 / 10 / 0   | 10 / 10 / 0   |
| src/sections/projects/LLMTracing/**tests**/LLMTracingView.dataset-span-selection.test.jsx         | 6 / 6 / 0     | 6 / 6 / 0     |
| src/sections/projects/LLMTracing/**tests**/LLMTracingView.environment-select-all.test.jsx         | 6 / 6 / 0     | 6 / 6 / 0     |
| src/sections/projects/LLMTracing/**tests**/LLMTracingView.idle-renders.test.jsx                   | 2 / 2 / 0     | 2 / 2 / 0     |
| src/sections/projects/LLMTracing/**tests**/LLMTracingView.link-filter-precedence.test.jsx         | 5 / 5 / 0     | 5 / 5 / 0     |
| src/sections/projects/LLMTracing/**tests**/LLMTracingView.list-empty-states.test.jsx              | 8 / 8 / 0     | 8 / 8 / 0     |
| src/sections/projects/LLMTracing/**tests**/LLMTracingView.missing-project-toasts.test.jsx         | 12 / 12 / 0   | 12 / 12 / 0   |
| src/sections/projects/LLMTracing/**tests**/LLMTracingView.restricted-replay.test.jsx              | 2 / 2 / 0     | 2 / 2 / 0     |
| src/sections/projects/LLMTracing/**tests**/LLMTracingView.saved-view-dirty-state.test.jsx         | 13 / 13 / 0   | 13 / 13 / 0   |
| src/sections/projects/LLMTracing/**tests**/LLMTracingView.shareWithProject.test.jsx               | 4 / 4 / 0     | 4 / 4 / 0     |
| src/sections/projects/LLMTracing/**tests**/LLMTracingView.spansToggle.test.jsx                    | 16 / 16 / 0   | 16 / 16 / 0   |
| src/sections/projects/LLMTracing/**tests**/LLMTracingView.voice-bulk-actions.test.jsx             | 4 / 4 / 0     | 4 / 4 / 0     |
| src/sections/projects/LLMTracing/**tests**/LLMTracingView.voice-compare-drawer.test.jsx           | 2 / 2 / 0     | 2 / 2 / 0     |
| src/sections/projects/LLMTracing/**tests**/LLMTracingView.voice-graph-scope.test.jsx              | 7 / 7 / 0     | 7 / 7 / 0     |
| src/sections/projects/LLMTracing/**tests**/ListCursorContinuationNotice.test.jsx                  | 4 / 4 / 0     | 4 / 4 / 0     |
| src/sections/projects/LLMTracing/**tests**/ObserveLinkOrigin.test.jsx                             | 2 / 2 / 0     | 2 / 2 / 0     |
| src/sections/projects/LLMTracing/**tests**/ObserveToolbar.bulk-selection-filter.test.jsx          | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/projects/LLMTracing/**tests**/ObserveToolbar.compare-capabilities.test.jsx           | 10 / 10 / 0   | 10 / 10 / 0   |
| src/sections/projects/LLMTracing/**tests**/ObserveToolbar.custom-date.test.jsx                    | 1 / 1 / 0     | 1 / 1 / 0     |
| src/sections/projects/LLMTracing/**tests**/ObserveToolbar.filter-target-switch.test.jsx           | 2 / 2 / 0     | 2 / 2 / 0     |
| src/sections/projects/LLMTracing/**tests**/ObserveToolbar.fitsWidth.test.jsx                      | 2 / 2 / 0     | 2 / 2 / 0     |
| src/sections/projects/LLMTracing/**tests**/ObserveToolbar.inputOutputSearch.test.jsx              | 10 / 10 / 0   | 10 / 10 / 0   |
| src/sections/projects/LLMTracing/**tests**/ObserveToolbar.moreMenu.test.jsx                       | 4 / 4 / 0     | 4 / 4 / 0     |
| src/sections/projects/LLMTracing/**tests**/ObserveToolbar.spans-toggle.test.jsx                   | 7 / 7 / 0     | 7 / 7 / 0     |
| src/sections/projects/LLMTracing/**tests**/ObserveToolbar.status-filter.test.jsx                  | 49 / 49 / 0   | 49 / 49 / 0   |
| src/sections/projects/LLMTracing/**tests**/ObserveToolbar.timestamp-filter.test.jsx               | 8 / 8 / 0     | 8 / 8 / 0     |
| src/sections/projects/LLMTracing/**tests**/ReplayTraces.test.jsx                                  | 1 / 1 / 0     | 1 / 1 / 0     |
| src/sections/projects/LLMTracing/**tests**/SelectAllBanner.test.jsx                               | 2 / 2 / 0     | 2 / 2 / 0     |
| src/sections/projects/LLMTracing/**tests**/SpanGrid.evalHeading.test.jsx                          | -             | 1 / 1 / 0     |
| src/sections/projects/LLMTracing/**tests**/SpanGrid.fitHeight.test.jsx                            | -             | 2 / 2 / 0     |
| src/sections/projects/LLMTracing/**tests**/SpanStatusReadability.test.jsx                         | 15 / 15 / 0   | 15 / 15 / 0   |
| src/sections/projects/LLMTracing/**tests**/TraceFilterPanel.phoneConditionRow.test.jsx            | 6 / 6 / 0     | 6 / 6 / 0     |
| src/sections/projects/LLMTracing/**tests**/TraceFilterPanel.test.jsx                              | 241 / 241 / 0 | 241 / 241 / 0 |
| src/sections/projects/LLMTracing/**tests**/TraceFilterPanel.timestamp-filter.test.jsx             | 6 / 6 / 0     | 6 / 6 / 0     |
| src/sections/projects/LLMTracing/**tests**/TraceGrid.attribute-keys.test.jsx                      | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/projects/LLMTracing/**tests**/TraceGrid.bookmark-truncated.test.jsx                  | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/projects/LLMTracing/**tests**/TraceGrid.bookmark.test.jsx                            | 8 / 8 / 0     | 8 / 8 / 0     |
| src/sections/projects/LLMTracing/**tests**/TraceSpanGrid.cursor-continuation.test.jsx             | 67 / 67 / 0   | 67 / 67 / 0   |
| src/sections/projects/LLMTracing/**tests**/TraceSpanGrid.empty-overlay.test.jsx                   | 8 / 8 / 0     | 8 / 8 / 0     |
| src/sections/projects/LLMTracing/**tests**/TraceSpanGrid.list-window.test.jsx                     | 6 / 6 / 0     | 10 / 10 / 0   |
| src/sections/projects/LLMTracing/**tests**/TraceSpanGrid.nameAndTimestamp.test.jsx                | -             | 28 / 28 / 0   |
| src/sections/projects/LLMTracing/**tests**/TraceSpanGrid.phoneTimestamp.test.jsx                  | -             | 22 / 22 / 0   |
| src/sections/projects/LLMTracing/**tests**/annotation-columns.test.js                             | 7 / 7 / 0     | 7 / 7 / 0     |
| src/sections/projects/LLMTracing/**tests**/applyQuickFilters.test.js                              | 17 / 17 / 0   | 17 / 17 / 0   |
| src/sections/projects/LLMTracing/**tests**/attributeKeyCursorPagination.test.js                   | 11 / 11 / 0   | 11 / 11 / 0   |
| src/sections/projects/LLMTracing/**tests**/autoApplyFilters.test.jsx                              | 27 / 27 / 0   | 27 / 27 / 0   |
| src/sections/projects/LLMTracing/**tests**/buildAddEvalsDraft.predicates.test.js                  | 15 / 15 / 0   | 15 / 15 / 0   |
| src/sections/projects/LLMTracing/**tests**/buildAddEvalsDraft.test.js                             | 6 / 6 / 0     | 6 / 6 / 0     |
| src/sections/projects/LLMTracing/**tests**/captureListCoverage.test.jsx                           | 15 / 15 / 0   | 15 / 15 / 0   |
| src/sections/projects/LLMTracing/**tests**/cleanDataTableCursorPause.test.js                      | 1 / 1 / 0     | 1 / 1 / 0     |
| src/sections/projects/LLMTracing/**tests**/defaultColumns.test.js                                 | 12 / 12 / 0   | 12 / 12 / 0   |
| src/sections/projects/LLMTracing/**tests**/evalCellModel.test.js                                  | 6 / 6 / 0     | 6 / 6 / 0     |
| src/sections/projects/LLMTracing/**tests**/evalGlyph.test.js                                      | 1 / 1 / 0     | 1 / 1 / 0     |
| src/sections/projects/LLMTracing/**tests**/evalTileOverflow.test.jsx                              | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/projects/LLMTracing/**tests**/filterValuePickerUtils.test.js                         | 7 / 7 / 0     | 7 / 7 / 0     |
| src/sections/projects/LLMTracing/**tests**/filterValuePickerWhitespace.test.js                    | 9 / 9 / 0     | 9 / 9 / 0     |
| src/sections/projects/LLMTracing/**tests**/filter_persistence.test.js                             | 2 / 2 / 0     | 2 / 2 / 0     |
| src/sections/projects/LLMTracing/**tests**/formatters.test.js                                     | 21 / 21 / 0   | 21 / 21 / 0   |
| src/sections/projects/LLMTracing/**tests**/formatters.walkCostFormat.test.jsx                     | 6 / 6 / 0     | 6 / 6 / 0     |
| src/sections/projects/LLMTracing/**tests**/getTraceListColumnDefs.tags.test.js                    | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/projects/LLMTracing/**tests**/inputOutputSearch.test.js                              | 2 / 2 / 0     | 2 / 2 / 0     |
| src/sections/projects/LLMTracing/**tests**/listCursorPagination.test.js                           | 81 / 81 / 0   | 81 / 81 / 0   |
| src/sections/projects/LLMTracing/**tests**/listPagerState.test.js                                 | 28 / 28 / 0   | 28 / 28 / 0   |
| src/sections/projects/LLMTracing/**tests**/listTotalMetadata.select-all-empty.test.js             | 7 / 7 / 0     | 7 / 7 / 0     |
| src/sections/projects/LLMTracing/**tests**/listTotalMetadata.test.js                              | 10 / 10 / 0   | 10 / 10 / 0   |
| src/sections/projects/LLMTracing/**tests**/listWindowEmptyState.test.js                           | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/projects/LLMTracing/**tests**/normalizeConfigKeys.test.js                            | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/projects/LLMTracing/**tests**/normalizeFilterRowOperator.is_alias.test.js            | 19 / 19 / 0   | 19 / 19 / 0   |
| src/sections/projects/LLMTracing/**tests**/numericValidation.test.js                              | 13 / 13 / 0   | 13 / 13 / 0   |
| src/sections/projects/LLMTracing/**tests**/observeListPayload.test.js                             | 6 / 6 / 0     | 6 / 6 / 0     |
| src/sections/projects/LLMTracing/**tests**/observedUsagePlainCopy.test.jsx                        | 8 / 8 / 0     | 8 / 8 / 0     |
| src/sections/projects/LLMTracing/**tests**/projectSourceMode.test.js                              | 10 / 10 / 0   | 10 / 10 / 0   |
| src/sections/projects/LLMTracing/**tests**/qa5-filter-names.test.jsx                              | 1 / 1 / 0     | 1 / 1 / 0     |
| src/sections/projects/LLMTracing/**tests**/savedViewColumns.test.js                               | 37 / 37 / 0   | 37 / 37 / 0   |
| src/sections/projects/LLMTracing/**tests**/spanPhysicalIdentity.test.js                           | 5 / 5 / 0     | 5 / 5 / 0     |
| src/sections/projects/LLMTracing/**tests**/spanReadReference.test.js                              | 33 / 33 / 0   | 33 / 33 / 0   |
| src/sections/projects/LLMTracing/**tests**/states.history.test.js                                 | 2 / 2 / 0     | 2 / 2 / 0     |
| src/sections/projects/LLMTracing/**tests**/statusMessageFilter.test.js                            | 8 / 8 / 0     | 8 / 8 / 0     |
| src/sections/projects/LLMTracing/**tests**/tabStore.test.js                                       | 11 / 11 / 0   | 11 / 11 / 0   |
| src/sections/projects/LLMTracing/**tests**/traceGridRowId.test.js                                 | 4 / 4 / 0     | 4 / 4 / 0     |
| src/sections/projects/LLMTracing/**tests**/usageSort.test.js                                      | 2 / 2 / 0     | 2 / 2 / 0     |
| src/sections/projects/LLMTracing/**tests**/usageSortHeader.test.jsx                               | 2 / 2 / 0     | 2 / 2 / 0     |
| src/sections/projects/LLMTracing/**tests**/useCursorAttributeInventory.test.jsx                   | 19 / 19 / 0   | 19 / 19 / 0   |
| src/sections/projects/LLMTracing/**tests**/useCursorGridPagination.range.test.js                  | 5 / 5 / 0     | 5 / 5 / 0     |
| src/sections/projects/LLMTracing/**tests**/useCursorGridPagination.test.js                        | 14 / 14 / 0   | 14 / 14 / 0   |
| src/sections/projects/LLMTracing/**tests**/useExactTraceAttributeProperties.test.jsx              | 28 / 28 / 0   | 28 / 28 / 0   |
| src/sections/projects/LLMTracing/**tests**/useLLMTracingFilters.live-presets.test.js              | 28 / 28 / 0   | 28 / 28 / 0   |
| src/sections/projects/LLMTracing/**tests**/useLLMTracingFilters.preset-dates.test.jsx             | 21 / 21 / 0   | 21 / 21 / 0   |
| src/sections/projects/LLMTracing/**tests**/useTraceGridHeight.test.js                             | -             | 3 / 3 / 0     |
| src/sections/projects/LLMTracing/**tests**/usersFilterCapabilities.test.jsx                       | 19 / 19 / 0   | 19 / 19 / 0   |
| src/sections/projects/LLMTracing/**tests**/viewMode.test.js                                       | 8 / 8 / 0     | 8 / 8 / 0     |
| src/sections/projects/LLMTracing/**tests**/voiceCallFilterFields.test.js                          | 6 / 6 / 0     | 6 / 6 / 0     |
| src/sections/tasks/**tests**/TaskCreatePage.calmValidation.test.jsx                               | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/tasks/**tests**/TaskCreatePage.emptyProject.test.jsx                                 | 9 / 9 / 0     | 9 / 9 / 0     |
| src/sections/tasks/**tests**/TaskCreatePage.mixed-filters.test.jsx                                | 5 / 5 / 0     | 5 / 5 / 0     |
| src/sections/tasks/**tests**/TaskCreatePage.noObserveProject.test.jsx                             | 6 / 6 / 0     | 6 / 6 / 0     |
| src/sections/tasks/**tests**/TaskDetailPage.polling.test.jsx                                      | 8 / 8 / 0     | 8 / 8 / 0     |
| src/sections/tasks/**tests**/TaskDetailPage.previewPolling.test.jsx                               | 2 / 2 / 0     | 2 / 2 / 0     |
| src/sections/tasks/**tests**/TaskDetailPage.runningSave.test.jsx                                  | 5 / 5 / 0     | 5 / 5 / 0     |
| src/sections/tasks/**tests**/TaskDetailPage.sampling-audit.test.jsx                               | 1 / 1 / 0     | 1 / 1 / 0     |
| src/sections/tasks/**tests**/TaskDetailPage.saveGuards.test.jsx                                   | 7 / 7 / 0     | 11 / 11 / 0   |
| src/sections/tasks/**tests**/TaskDetailPage.test.jsx                                              | 30 / 30 / 0   | 30 / 30 / 0   |
| src/sections/tasks/**tests**/TaskHeader.phone.test.jsx                                            | 4 / 4 / 0     | 4 / 4 / 0     |
| src/sections/tasks/**tests**/TaskPages.accessibility.test.jsx                                     | 10 / 10 / 0   | 10 / 10 / 0   |
| src/sections/tasks/**tests**/focusFirstInvalid.test.js                                            | 4 / 4 / 0     | 4 / 4 / 0     |
| src/sections/tasks/**tests**/taskEvalMapping.test.js                                              | 22 / 22 / 0   | 22 / 22 / 0   |
| src/sections/tasks/**tests**/taskProjectKind.test.js                                              | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/tasks/**tests**/taskRunTrace.test.js                                                 | 5 / 5 / 0     | 5 / 5 / 0     |
| src/sections/tasks/components/SamplingAuditPanel.test.jsx                                         | 11 / 11 / 0   | 11 / 11 / 0   |
| src/sections/tasks/components/SamplingPolicyEditor.liveCustomIdLimit.test.jsx                     | 2 / 2 / 0     | 2 / 2 / 0     |
| src/sections/tasks/components/SamplingPolicyEditor.test.jsx                                       | 41 / 41 / 0   | 41 / 41 / 0   |
| src/sections/tasks/components/**tests**/DuplicateTaskDialog.webhookNote.test.jsx                  | 2 / 2 / 0     | 2 / 2 / 0     |
| src/sections/tasks/components/**tests**/SamplingRequestErrors.integration.test.jsx                | 48 / 48 / 0   | 48 / 48 / 0   |
| src/sections/tasks/components/**tests**/TaskConfigPanel.bottomInset.test.jsx                      | 2 / 2 / 0     | 2 / 2 / 0     |
| src/sections/tasks/components/**tests**/TaskConfigPanel.drawer.test.jsx                           | 14 / 14 / 0   | 14 / 14 / 0   |
| src/sections/tasks/components/**tests**/TaskConfigPanel.keyboard.test.jsx                         | 5 / 5 / 0     | 5 / 5 / 0     |
| src/sections/tasks/components/**tests**/TaskConfigPanel.noProjects.test.jsx                       | 4 / 4 / 0     | 4 / 4 / 0     |
| src/sections/tasks/components/**tests**/TaskConfigPanel.scrollReset.test.jsx                      | 1 / 1 / 0     | 1 / 1 / 0     |
| src/sections/tasks/components/**tests**/TaskFilterBar.nativeIdSave.test.js                        | 55 / 55 / 0   | 55 / 55 / 0   |
| src/sections/tasks/components/**tests**/TaskFilterBar.render.test.jsx                             | 2 / 2 / 0     | 2 / 2 / 0     |
| src/sections/tasks/components/**tests**/TaskFilterBar.voiceCalls.test.js                          | 36 / 36 / 0   | 36 / 36 / 0   |
| src/sections/tasks/components/**tests**/TaskLivePreview.cursor.test.jsx                           | 45 / 45 / 0   | 45 / 45 / 0   |
| src/sections/tasks/components/**tests**/TaskLivePreview.emptyProject.test.jsx                     | 7 / 7 / 0     | 7 / 7 / 0     |
| src/sections/tasks/components/**tests**/TaskLivePreview.guidance.test.jsx                         | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/tasks/components/**tests**/TaskLivePreview.plainValues.test.jsx                      | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/tasks/components/**tests**/TaskLivePreview.resolve.test.jsx                          | 7 / 7 / 0     | 7 / 7 / 0     |
| src/sections/tasks/components/**tests**/TaskLivePreview.sampling.test.jsx                         | 13 / 13 / 0   | 13 / 13 / 0   |
| src/sections/tasks/components/**tests**/TaskLivePreview.test.jsx                                  | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/tasks/components/**tests**/TaskLivePreview.testScope.test.jsx                        | 9 / 9 / 0     | 9 / 9 / 0     |
| src/sections/tasks/components/**tests**/TaskPanels.status.test.jsx                                | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/tasks/components/**tests**/TaskProjectField.contrast.test.jsx                        | 6 / 6 / 0     | 6 / 6 / 0     |
| src/sections/tasks/components/**tests**/TaskProjectField.noId.test.jsx                            | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/tasks/components/**tests**/TaskProjectField.placeholder.test.jsx                     | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/tasks/components/**tests**/TaskRunTraceDrawer.test.jsx                               | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/tasks/components/**tests**/TaskSchedulingSection.test.jsx                            | 12 / 12 / 0   | 12 / 12 / 0   |
| src/sections/tasks/components/**tests**/TaskSchedulingSection.timeWindowWrap.test.jsx             | 6 / 6 / 0     | 6 / 6 / 0     |
| src/sections/tasks/components/**tests**/TaskSchedulingSection.utcWindow.test.jsx                  | -             | 4 / 4 / 0     |
| src/sections/tasks/components/**tests**/TaskUsageTab.chosenModel.test.jsx                         | 2 / 2 / 0     | 2 / 2 / 0     |
| src/sections/tasks/components/**tests**/TaskUsageTab.completedRuns.test.jsx                       | -             | 6 / 6 / 0     |
| src/sections/tasks/components/**tests**/TaskUsageTab.dateRange.test.jsx                           | 2 / 2 / 0     | 2 / 2 / 0     |
| src/sections/tasks/components/**tests**/TaskUsageTab.emptyScope.test.jsx                          | 2 / 2 / 0     | 2 / 2 / 0     |
| src/sections/tasks/components/**tests**/TaskUsageTab.guidance.test.jsx                            | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/tasks/components/**tests**/TaskUsageTab.phoneLayout.test.jsx                         | 3 / 3 / 0     | 3 / 3 / 0     |
| src/sections/tasks/components/**tests**/TaskUsageTab.runPanelA11y.test.jsx                        | 2 / 2 / 0     | 3 / 3 / 0     |
| src/sections/tasks/components/**tests**/TaskUsageTab.runPanelFit.test.jsx                         | -             | 2 / 2 / 0     |
| src/sections/tasks/components/**tests**/TaskUsageTab.stats.test.jsx                               | 1 / 1 / 0     | 1 / 1 / 0     |
| src/sections/tasks/components/**tests**/TaskUsageTab.traceDrawer.test.jsx                         | 20 / 20 / 0   | 20 / 20 / 0   |
| src/sections/tasks/components/**tests**/buildApiFilterArray.test.js                               | 41 / 41 / 0   | 41 / 41 / 0   |
| src/sections/tasks/components/**tests**/previewMixedFilterMatrix.test.jsx                         | 64 / 64 / 0   | 64 / 64 / 0   |
| src/sections/tasks/components/**tests**/sampling_selection_summary.clock.test.jsx                 | -             | 4 / 4 / 0     |
| src/sections/tasks/components/**tests**/task-panels-status-phone-width.test.jsx                   | 1 / 1 / 0     | 1 / 1 / 0     |
| src/sections/tasks/components/compactSamplingLabel.test.js                                        | 5 / 5 / 0     | 5 / 5 / 0     |
| src/sections/tasks/components/sampling_field_picker.test.jsx                                      | 12 / 12 / 0   | 12 / 12 / 0   |
| src/sections/tasks/components/sampling_polish.test.jsx                                            | 4 / 4 / 0     | 4 / 4 / 0     |
| src/sections/tasks/components/sampling_polish_v3.test.jsx                                         | 22 / 22 / 0   | 22 / 22 / 0   |
| src/sections/tasks/components/sampling_preview_words.test.jsx                                     | 13 / 13 / 0   | 13 / 13 / 0   |
| src/sections/tasks/components/sampling_selection_summary.test.jsx                                 | 10 / 10 / 0   | 10 / 10 / 0   |
| src/sections/tasks/components/sampling_zero_reason.test.jsx                                       | 5 / 5 / 0     | 5 / 5 / 0     |
| src/sections/tasks/components/simpleSamplingPolicy.test.js                                        | 11 / 11 / 0   | 11 / 11 / 0   |
| src/sections/tasks/components/task_panels.test.jsx                                                | 1 / 1 / 0     | 1 / 1 / 0     |
| src/sections/tasks/components/task_sampling_section.test.jsx                                      | 58 / 58 / 0   | 58 / 58 / 0   |
| src/sections/tasks/hooks/**tests**/useTaskUsage.test.jsx                                          | 4 / 4 / 0     | 4 / 4 / 0     |
| src/utils/Mixpanel/**tests**/mixpanel-sent-properties.test.js                                     | 29 / 29 / 0   | 29 / 29 / 0   |
| src/utils/Mixpanel/**tests**/mixpanel.test.js                                                     | 17 / 17 / 0   | 17 / 17 / 0   |
| src/utils/**tests**/agGridPagination.test.js                                                      | 2 / 2 / 0     | 2 / 2 / 0     |
| src/utils/**tests**/analytics-scrub.test.js                                                       | 107 / 107 / 0 | 107 / 107 / 0 |
| src/utils/**tests**/analytics-url.test.js                                                         | 52 / 52 / 0   | 52 / 52 / 0   |
| src/utils/**tests**/apexchartsCompat.test.js                                                      | 2 / 2 / 0     | 2 / 2 / 0     |
| src/utils/**tests**/axios.expression-contract.test.js                                             | 2 / 2 / 0     | 2 / 2 / 0     |
| src/utils/**tests**/axios.gateway-auth.test.js                                                    | 21 / 21 / 0   | 21 / 21 / 0   |
| src/utils/**tests**/axios.read-query.test.js                                                      | 33 / 33 / 0   | 33 / 33 / 0   |
| src/utils/**tests**/axios.test.js                                                                 | 28 / 28 / 0   | 28 / 28 / 0   |
| src/utils/**tests**/canonicalKeys.test.js                                                         | 10 / 10 / 0   | 10 / 10 / 0   |
| src/utils/**tests**/copyToClipboard.test.js                                                       | 12 / 12 / 0   | 12 / 12 / 0   |
| src/utils/**tests**/deploymentMcpUrl.test.js                                                      | 3 / 3 / 0     | 3 / 3 / 0     |
| src/utils/**tests**/drawerLayer.test.js                                                           | 2 / 2 / 0     | 2 / 2 / 0     |
| src/utils/**tests**/errorUtils.test.js                                                            | 42 / 42 / 0   | 42 / 42 / 0   |
| src/utils/**tests**/evalQualityMetrics.test.js                                                    | 170 / 170 / 0 | 170 / 170 / 0 |
| src/utils/**tests**/evalStatus.test.js                                                            | 32 / 32 / 0   | 32 / 32 / 0   |
| src/utils/**tests**/extractVariablesFromMessages.test.js                                          | 11 / 11 / 0   | 11 / 11 / 0   |
| src/utils/**tests**/format-trace-time-short.test.js                                               | -             | 4 / 4 / 0     |
| src/utils/**tests**/format-trace-timestamp.test.js                                                | -             | 3 / 3 / 0     |
| src/utils/**tests**/fuzzySearch.test.js                                                           | 21 / 21 / 0   | 21 / 21 / 0   |
| src/utils/**tests**/http-mutation-refusals.real.test.jsx                                          | 12 / 12 / 0   | 12 / 12 / 0   |
| src/utils/**tests**/interpolateColorTokenBasedOnScore.test.js                                     | 4 / 4 / 0     | 4 / 4 / 0     |
| src/utils/**tests**/jinjaVariables.test.ts                                                        | 5 / 5 / 0     | 5 / 5 / 0     |
| src/utils/**tests**/keymap.test.js                                                                | 31 / 31 / 0   | 31 / 31 / 0   |
| src/utils/**tests**/labelKeepingDifference.test.js                                                | -             | 18 / 18 / 0   |
| src/utils/**tests**/lazyWithRetry.test.js                                                         | 13 / 13 / 0   | 13 / 13 / 0   |
| src/utils/**tests**/logger-sentry.test.ts                                                         | 3 / 3 / 0     | 3 / 3 / 0     |
| src/utils/**tests**/mergeRefs.test.ts                                                             | 3 / 3 / 0     | 3 / 3 / 0     |
| src/utils/**tests**/mixedRunsRefusal.test.jsx                                                     | 9 / 9 / 0     | 9 / 9 / 0     |
| src/utils/**tests**/nonReactRecovery.test.js                                                      | 14 / 14 / 0   | 14 / 14 / 0   |
| src/utils/**tests**/normalizeRecordings.test.js                                                   | 3 / 3 / 0     | 3 / 3 / 0     |
| src/utils/**tests**/planFormatters.test.js                                                        | 2 / 2 / 0     | 2 / 2 / 0     |
| src/utils/**tests**/platformObserveAvailability.test.jsx                                          | 13 / 13 / 0   | 13 / 13 / 0   |
| src/utils/**tests**/preloadRecovery.test.js                                                       | 13 / 13 / 0   | 13 / 13 / 0   |
| src/utils/**tests**/prototype.test.js                                                             | 4 / 4 / 0     | 4 / 4 / 0     |
| src/utils/**tests**/prototypeObserveUtils.test.js                                                 | 4 / 4 / 0     | 4 / 4 / 0     |
| src/utils/**tests**/providerDisplayName.test.js                                                   | 52 / 52 / 0   | 52 / 52 / 0   |
| src/utils/**tests**/queryReadState.partial.test.js                                                | 5 / 5 / 0     | 5 / 5 / 0     |
| src/utils/**tests**/queryReadState.test.js                                                        | 59 / 59 / 0   | 59 / 59 / 0   |
| src/utils/**tests**/quillHtmlExport.test.jsx                                                      | 18 / 18 / 0   | 18 / 18 / 0   |
| src/utils/**tests**/responseFormat.test.js                                                        | 10 / 10 / 0   | 10 / 10 / 0   |
| src/utils/**tests**/rightDrawerPaperWidth.test.js                                                 | 2 / 2 / 0     | 2 / 2 / 0     |
| src/utils/**tests**/runStatus.test.js                                                             | 49 / 49 / 0   | 49 / 49 / 0   |
| src/utils/**tests**/saml-telemetry-bootstrap.test.js                                              | 16 / 16 / 0   | 16 / 16 / 0   |
| src/utils/**tests**/saml-telemetry-urls.test.js                                                   | 75 / 75 / 0   | 75 / 75 / 0   |
| src/utils/**tests**/seededRandom.test.js                                                          | 3 / 3 / 0     | 3 / 3 / 0     |
| src/utils/**tests**/service-worker-registration.test.js                                           | 3 / 3 / 0     | 3 / 3 / 0     |
| src/utils/**tests**/sessionReplayPolicy.test.js                                                   | 12 / 12 / 0   | 12 / 12 / 0   |
| src/utils/**tests**/startupHelpers.test.ts                                                        | 3 / 3 / 0     | 3 / 3 / 0     |
| src/utils/**tests**/stripAttributePathPrefix.test.js                                              | 7 / 7 / 0     | 7 / 7 / 0     |
| src/utils/**tests**/testExecutionErrorMessage.test.js                                             | 45 / 45 / 0   | 45 / 45 / 0   |
| src/utils/**tests**/w4-a-permissionDenied.test.js                                                 | 5 / 5 / 0     | 5 / 5 / 0     |
| src/utils/**tests**/workEmail.test.js                                                             | 5 / 5 / 0     | 5 / 5 / 0     |
| src/utils/auth/**tests**/clearStores.lazy.test.ts                                                 | 1 / 1 / 0     | 1 / 1 / 0     |
| src/utils/auth/**tests**/clearStores.test.js                                                      | 3 / 3 / 0     | 3 / 3 / 0     |
| src/utils/auth/**tests**/resetAllUserStores.coverage.test.js                                      | 4 / 4 / 0     | 4 / 4 / 0     |
| src/utils/auth/**tests**/resetAllUserStores.versionsAndRunTray.test.js                            | 2 / 2 / 0     | 2 / 2 / 0     |
| src/utils/auth/**tests**/userStoreResets.test.ts                                                  | 4 / 4 / 0     | 4 / 4 / 0     |
| src/utils/format-time.test.js                                                                     | 55 / 55 / 0   | 55 / 55 / 0   |
| src/utils/gridApi.test.js                                                                         | 3 / 3 / 0     | 3 / 3 / 0     |
| src/utils/localProviderLogo.test.js                                                               | 3 / 3 / 0     | 3 / 3 / 0     |
| src/utils/providerLogoCoverage.test.js                                                            | 1 / 1 / 0     | 1 / 1 / 0     |
| src/utils/queryDevtools.test.js                                                                   | 5 / 5 / 0     | 5 / 5 / 0     |
| src/utils/trace-id.test.js                                                                        | 9 / 9 / 0     | 9 / 9 / 0     |
| src/utils/utils.test.js                                                                           | 5 / 5 / 0     | 5 / 5 / 0     |

## eslint, prettier and test titles (tip)

- eslint over the 100 added or modified frontend source and test files: **0 errors** (38 warnings, all of kinds the
  files already carried: unused args, exhaustive-deps, react-refresh).
- `prettier --check` over the same 100 files: clean.
- Banned words in test titles (charge|billing|credit|money|cost|double|paid): **0**. The 423 test full names in the
  changed vitest files were read from the tip's vitest JSON, and the e2e `test(`/`test.step(` titles in the changed
  specs were checked too.

## L-06-13 browser check at 390 and 360

Harness: `l-06-13/harness/` (`run.sh.txt`, `measure.mjs.txt`, `main.jsx.txt`, `NullDrawer.jsx.txt`).

- **What it renders:** Vite 5 serves the checkout's own `vite.config.js`. The page mounts the real `SpanGrid` and
  `TraceGrid` with the app theme, Inter fonts, the ag-grid setup and the CSS.
- **Browser:** headless Chromium 1140 (Playwright 1.48), UTC, light theme, device scale 1, with a 16 px page gutter.
- **Mocked:** only the list API responses (6 rows, start times such as `2026-11-28T19:41:53Z`, 68-character names)
  and the two detail drawers, which are not rendered.
- **Measurement:** scroll the centre viewport to the Timestamp column's left offset, as the walk's `headerScroll`
  did. Then measure every `[col-id=start_time]` cell box against `.ag-center-cols-viewport`, with a 1.5 px tolerance.
- **What it is not:** a component-level browser check, not the full-stack walk; no backend stack runs on this VM.

| arm                                  | grid      | width     | centre viewport x | Timestamp cells x (min-max) | `<time>` text x | column px | result   |
| ------------------------------------ | --------- | --------- | ----------------- | --------------------------- | --------------- | --------- | -------- |
| fold commit 48fdaeae (no ts-patches) | Spans     | 390       | 176-374           | 176-**448**                 | 269-424         | 272       | FAIL     |
| fold commit 48fdaeae                 | Spans     | 360       | 176-344           | 176-**448**                 | 269-424         | 272       | FAIL     |
| fold commit 48fdaeae                 | Traces    | 390 / 360 | 176-374 / 176-344 | 176-448                     | 269-424         | 272       | FAIL     |
| **tip 8bfe2927**                     | **Spans** | **390**   | **176-374**       | **176-336**                 | 239-316         | 160       | **PASS** |
| **tip 8bfe2927**                     | **Spans** | **360**   | **176-344**       | **176-336**                 | 239-316         | 160       | **PASS** |
| tip 8bfe2927                         | Traces    | 390 / 360 | 176-374 / 176-344 | 176-336                     | 239-316         | 160       | PASS     |

- **The failing arm reproduces the walk:** text right edge 424 and centre viewport right edge 374, as in
  `docs/ux/ome28-build/RESULT.md`.
- **At the tip:** each phone cell shows "Nov 28, 2026" over "19:41:53 UTC", with no overflow (scrollWidth 75 =
  clientWidth 75). The header box is 176-336 and reads "Timestamp" whole. The Spans box has 38 px to spare at 390
  and 8 px at 360.
- **Evidence:** `l-06-13/tip/` and `l-06-13/base/` hold measure.json and screenshots.

## gitleaks

gitleaks 8.30.1 (release tarball, SHA-256 checked against the release checksums) ran in `git` mode over
`3ce446cd..8bfe2927`. It scanned 8 commits (about 1.58 MB), with no repo config, an empty ignore path and
`--ignore-gitleaks-allow`: **no leaks found**.

## Known limits

1. **Backend tests not run:** the `futureagi/tracer` backend change (OME-28 subject 218: eval write time and judge
   model in trace detail) has no pytest run here. These tests need the Django settings and database stack, which
   this task may not open. The three files compile (`python3 -m py_compile`). Next step: run
   `futureagi/tracer/tests/test_ch25_trace_detail_v2.py` and `test_shared_projection_eval_run_time.py` on the
   backend test stack.
2. **Changed e2e flows not run:** EVAL-E2E-001, OBS-E2E-037, OBS-E2E-052, OBS-E2E-067, AGENT-E2E-001 and the
   native trace flow were not run; they need the full e2e stack. The resolution commits change no e2e file.
3. **No full-stack walk:** L-06-13 was measured with the component harness above, not the full-stack walk. Next
   step: re-run walk check L-06-13 (`docs/ux/ome28-build/walk-harness.spec.ts.txt`) at 390 and 360 on the e2e stack.
4. **Folder-group commits carry markers:** four of the five resolution commits still contain conflict markers in
   other folders; the marker check is empty from 23a3b08d on.
