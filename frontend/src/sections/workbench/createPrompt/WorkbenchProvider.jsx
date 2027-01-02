import React, {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useState,
  useRef,
} from "react";
import { flushSync } from "react-dom";
import PropTypes from "prop-types";
import { useEventCallback } from "@mui/material/utils";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useLocation, useNavigate, useParams } from "react-router";
import axios, { endpoints } from "src/utils/axios";
import { getRandomId, sanitizeContent } from "src/utils/utils";
import { useDebouncedFunction } from "src/hooks/use-debounced-function";
import { useSnackbar } from "src/components/snackbar";
import { RESPONSE_CODES } from "src/utils/constants";
import { useUrlState } from "src/routes/hooks/use-url-state";
import { useRestrictSimulateToEnvironments } from "src/hooks/useRestrictSimulateToEnvironments";
import { createDraftPayload, DefaultMessages } from "../constant";
import { isContentNotEmpty } from "./Playground/common";
import { modelConfigDefault, PromptWorkbenchContext } from "./WorkbenchContext";
import { visibleWorkbenchTab } from "./workbenchTab";
import {
  prefillOf,
  withPrefilledModel,
  withPrefilledVariables,
} from "./workbenchPrefill";
import {
  getVariables,
  handleAuthFailClose,
  normalizeConfigurationForLoad,
  normalizeConfigurationForSave,
  normalizeMessagesForLoad,
  runPromptOverSocket,
} from "./common";
import {
  isTemplateRefusal,
  runRefusalToast,
} from "./Playground/OutputSection/runRefusal";
import logger from "src/utils/logger";
import { usePromptStreamUrl } from "src/sections/workbench/createPrompt/hooks/usePromptStreamUrl";

const PROMPT_RUN_SOCKET_FALLBACK_MS = 10000;
const PROMPT_RUN_STATUS_TIMEOUT_MS = 120000;
const PROMPT_RUN_STATUS_INTERVAL_MS = 2500;
const EMPTY_SELECTED_VERSIONS = [];

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

const unwrapApiPayload = (payload) =>
  payload?.data?.result ?? payload?.data ?? payload?.result ?? payload;

const asArray = (value) => {
  if (Array.isArray(value)) return value;
  if (Array.isArray(value?.results)) return value.results;
  if (Array.isArray(value?.result)) return value.result;
  if (Array.isArray(value?.output)) return value.output;
  if (value && typeof value === "object") return Object.values(value);
  return [];
};

const buildPromptRunOutput = (runStatus) => {
  const payload = unwrapApiPayload(runStatus);
  const result = payload?.executions_result || {};
  const outputs = asArray(result.output);
  const metadataRows = asArray(result.metadata);
  const outputFormat =
    result.prompt_config_snapshot?.configuration?.output_format || "string";

  return outputs
    .filter((output) => output !== null && output !== undefined)
    .map((output, index) => {
      const metadata = metadataRows[index] || {};
      return {
        id: getRandomId(),
        text: typeof output === "string" ? output : JSON.stringify(output),
        metadata: {
          cost: metadata?.cost?.total_cost,
          pricingSource: metadata?.cost?.pricing_source,
          tokens: metadata?.usage?.total_tokens,
          promptTokens: metadata?.usage?.prompt_tokens,
          completionTokens: metadata?.usage?.completion_tokens,
          responseTime: metadata?.response_time,
          responseTimeUnit: metadata?.response_time_unit,
          // IT-R1 G4 (additive): what the model and its tools did.
          steps: metadata?.steps,
          tools: metadata?.tools,
          // IT-R2 G4 (additive): the tool choice used and the request sent.
          toolChoice: metadata?.tool_choice,
          request: metadata?.request,
        },
        outputFormat,
      };
    });
};

// `V3`, `v3` and `3` name the same prompt version.
const sameVersionName = (a, b) =>
  a != null &&
  b != null &&
  String(a).replace(/^v/i, "") === String(b).replace(/^v/i, "");

const postPrompt = (promptId, payload) => {
  // An unsaved prompt has no name yet. Keep the draft's own name.
  if (!payload.name) delete payload.name;
  return axios.post(
    endpoints.develop.runPrompt.runTemplatePrompt(promptId),
    payload,
  );
};

const isUnversionedDraft = (column) => column?.isDraft && !column.version;
const runColumnKey = (column, index) => column?.id ?? index;

const startDraftCreation = (pending, columnId, from) => {
  const entry = { columnId, from, status: "queued", dirty: false };
  entry.promise = new Promise((resolve) => {
    entry.resolve = resolve;
  });
  pending.set(columnId, entry);
  return entry;
};

const finishDraftCreation = (pending, columnId, error) => {
  const entry = pending.get(columnId);
  pending.delete(columnId);
  entry?.resolve(error);
};

const finishAllDraftCreations = (pending) => {
  for (const columnId of pending.keys()) finishDraftCreation(pending, columnId);
};

// The page CreatePrompt shows in place of the editor when the prompt can't be
// read: `no_saved_version` (a viewer opened a prompt nobody saved yet),
// `forbidden`, or `not_found` (a deleted prompt or a wrong link). Null for any
// other failure. A new prompt has no id and is never read, so it has none.
const promptAccessStateOf = (error) => {
  const status = error?.statusCode ?? error?.response?.status ?? error?.status;
  if (status === 404) return "not_found";
  if (status !== 403) return null;
  const code =
    error?.code ??
    error?.error_code ??
    error?.response?.data?.code ??
    error?.response?.data?.error_code;
  return code === "no_saved_version" ? "no_saved_version" : "forbidden";
};

const WorkbenchProvider = ({ children }) => {
  const { id } = useParams();
  const location = useLocation();
  const navigate = useNavigate();
  const isNewPromptDraft = !id || id === "new";
  const promptIdRef = useRef(id);
  if (!isNewPromptDraft) {
    promptIdRef.current = id;
  } else if (!promptIdRef.current) {
    promptIdRef.current = id;
  }
  const createDraftPromiseRef = useRef(null);
  // The folder the new prompt was started from.
  const promptFolderRef = useRef(null);
  const mountedRef = useRef(false);
  // Own waits by column identity, not position: Compare can move the columns
  // or replace them while a draft is being created.
  const pendingRunsRef = useRef(new Map());
  const draftCreation = useRef(new Map());
  const streamingIds = useRef({});
  const queryClient = useQueryClient();

  //Multi States
  const restrictSimulateToEnvironments = useRestrictSimulateToEnvironments();
  const [urlTab, setCurrentTab] = useUrlState("tab", "Playground");
  const currentTab = visibleWorkbenchTab(
    urlTab,
    restrictSimulateToEnvironments,
  );
  const [selectedVersions, setSelectedVersions] = useUrlState(
    "selected-versions",
    EMPTY_SELECTED_VERSIONS,
  );
  const selectedVersionsRef = useRef(selectedVersions);
  selectedVersionsRef.current = selectedVersions;
  const [prompts, setPrompts] = useState([]);
  const [placeholders, setPlaceholders] = useState([]);
  const [placeholderData, setPlaceholderData] = useState({});
  const [originalPlaceholderData, setOriginalPlaceholderData] = useState({});
  const [results, setResults] = useState(() => {
    if (selectedVersions.length === 0) {
      return [
        {
          output: [],
          isAnimating: false,
          metadata: {},
          outputFormat: "string",
        },
      ];
    }
    return selectedVersions.map(() => ({
      output: [],
      isAnimating: false,
      metadata: {},
      outputFormat: "string",
    }));
  });
  const [modelConfig, setModelConfig] = useState(() => {
    if (selectedVersions.length === 0) {
      return [{ ...modelConfigDefault }];
    }
    return selectedVersions.map(() => ({
      ...modelConfigDefault,
    }));
  });
  const [loadingStatus, setLoadingStatus] = useState(() => {
    if (selectedVersions.length === 0) {
      return [false];
    }
    return selectedVersions.map(() => false);
  });
  // Which columns are running right now, for the stream handler (setWsData).
  // A run can open its stream from a render older than the one that marked
  // it as running: Run anyway in the empty-variable box starts the run once
  // the box has closed. Read from the closure, that handler then dropped
  // every message of the run, its answer and its end included, and the
  // output stayed on "Creating your final output..." for good.
  const loadingStatusRef = useRef(loadingStatus);
  loadingStatusRef.current = loadingStatus;

  // Singular global states
  const [versionHistoryOpen, setVersionHistoryOpen] = useState(false);
  const [variableDrawerOpen, setVariableDrawerOpen] = useState(false);
  const [isImportDatasetDrawerOpen, setImportDatasetDrawerOpen] =
    useState(false);
  const [variableData, setVariableData] = useState({});
  const variableDataRef = useRef(variableData);
  useLayoutEffect(() => {
    variableDataRef.current = variableData;
  }, [variableData]);
  const pendingVariableCommits = useRef(new Set()).current;
  const editedVariableColumns = useRef(new Set());
  // `Open in Prompts with this row ↗` (results drawer, PRODUCT-SPEC M12;
  // L7b G8): the router state is read ONCE at mount (a later navigate that
  // writes the selected versions into the URL drops location.state) and
  // applied after the ?version= restore below has settled, so the row's
  // variables, the run's model and its params win over the draft's values.
  const { state: locationState, search: mountSearch } = useLocation();
  const prefillRef = useRef(prefillOf(locationState));
  const [versionSettled, setVersionSettled] = useState(
    () => !new URLSearchParams(mountSearch).get("version"),
  );
  useEffect(() => {
    const prefill = prefillRef.current;
    if (!prefill || !versionSettled || !Object.keys(variableData).length)
      return;
    prefillRef.current = null;
    if (prefill.variables)
      setVariableData((prev) =>
        withPrefilledVariables(prev, prefill.variables),
      );
    if (prefill.model || prefill.params)
      setModelConfig((prev) =>
        prev.map((config, index) =>
          index === 0 ? withPrefilledModel(config, prefill) : config,
        ),
      );
  }, [versionSettled, variableData]);
  const [promptName, setPromptName] = useState("");
  const [openSelectModel, setOpenSelectModel] = useState(null);
  const [valuesChanged, setValuesChanged] = useState(false);
  const [templateFormat, setTemplateFormat] = useState("mustache");
  const stoppedIds = useRef([]);
  const runningVersionIndexMapping = useRef({});
  const activeSocketsRef = useRef({});
  // Skip the next getPrompt(latest) load when collapsing compare -> single.
  const skipLatestLoadOnce = useRef(false);
  const getPromptStreamUrl = usePromptStreamUrl();

  // On exit there is no next render. Flush before the debounce cleanup and
  // keep a final edit tied to the draft being created, even after navigation.
  const flushVariablesOnExit = useEventCallback(() => {
    pendingVariableCommits.forEach((commit) => commit());
    selectedVersions.forEach((column, index) => {
      if (!editedVariableColumns.current.has(column.id)) return;
      const entry = draftCreation.current.get(column.id);
      if (entry?.status === "queued") {
        void createDrafts([{ entry, prompt: draftPrompt(index) }]);
      } else if (entry?.dirty) {
        const payload = getSaveTemplatePayload(index, false);
        const save = (version) => {
          if (!version) {
            logger.error("Prompt draft creation failed");
            return;
          }
          postPrompt(id, { ...payload, version }).catch((error) =>
            logger.error("Prompt save failed", error),
          );
        };
        if (entry.version) save(entry.version);
        else entry.saveOnExit = save;
      } else if (column.isDraft && column.version) {
        // The debouncer logs any rejection.
        void debouncedSaveOrRunPromptTemplate.flush(index).catch(() => {});
      }
    });
  });

  // Close all active sockets on unmount to prevent leaks
  useEffect(() => {
    mountedRef.current = true;
    const pendingDrafts = draftCreation.current;
    return () => {
      mountedRef.current = false;
      flushVariablesOnExit();
      Object.values(activeSocketsRef.current).forEach((s) => s?.close());
      activeSocketsRef.current = {};
      finishAllDraftCreations(pendingDrafts);
    };
  }, [flushVariablesOnExit]);

  // const { socket, sendMessage: sendSocketMessage } = useSocket();
  const { enqueueSnackbar } = useSnackbar();

  const isEmptyPrompt = useMemo(() => {
    return prompts.reduce((indices, { prompts: promptsArray }, index) => {
      const hasContent = promptsArray.some((prompt) => {
        if (prompt.role === "system") return false;
        return isContentNotEmpty(prompt.content);
      });
      if (!hasContent) {
        indices.push(index);
      }
      return indices;
    }, []);
  }, [prompts]);

  const setSelectedVersionByIndex = (index, valueOrUpdater) => {
    setSelectedVersions((pre) => {
      const newPre = [...pre];
      const newValue =
        typeof valueOrUpdater === "function"
          ? { id: pre[index]?.id, ...valueOrUpdater(pre[index]) }
          : { ...valueOrUpdater };

      newPre[index] = newValue;
      return newPre;
    });
  };

  const setPromptsByIndex = (index, valueOrUpdater) => {
    setPrompts((pre) => {
      const newPre = [...pre];
      const newValue =
        typeof valueOrUpdater === "function"
          ? {
              id: pre[index]?.id,
              prompts: valueOrUpdater(pre[index]?.prompts ?? []),
            }
          : valueOrUpdater;

      newPre[index] = newValue;
      return newPre;
    });
  };

  const setPlaceholdersByIndex = (index, valueOrUpdater) => {
    setPlaceholders((pre) => {
      const newPre = [...pre];
      const newValue =
        typeof valueOrUpdater === "function"
          ? valueOrUpdater(pre[index] || [])
          : valueOrUpdater;

      newPre[index] = Array.isArray(newValue) ? newValue : [];
      return newPre;
    });
  };

  const setResultsByIndex = useCallback((index, valueOrUpdater) => {
    setResults((pre) => {
      const newPre = [...pre];
      const newValue =
        typeof valueOrUpdater === "function"
          ? valueOrUpdater(pre[index])
          : valueOrUpdater;

      newPre[index] = newValue;
      return newPre;
    });
  }, []);

  const setModelConfigByIndex = (index, valueOrUpdater) => {
    setModelConfig((pre) => {
      const newPre = [...pre];
      const newValue =
        typeof valueOrUpdater === "function"
          ? { id: pre[index]?.id, ...valueOrUpdater(pre[index]) }
          : valueOrUpdater;

      newPre[index] = newValue;
      return newPre;
    });
  };

  const setLoadingStatusByIndex = useCallback((index, valueOrUpdater) => {
    setLoadingStatus((pre) => {
      const newPre = [...pre];
      newPre[index] =
        typeof valueOrUpdater === "function"
          ? valueOrUpdater(pre[index])
          : valueOrUpdater;
      return newPre;
    });
  }, []);

  const reset = () => {
    setSelectedVersions([]);
    setVariableData({});
    setPrompts([]);
    setPlaceholders([]);
    setPlaceholderData({});
    setOriginalPlaceholderData({});
    setModelConfig([{ ...modelConfigDefault }]);
    setResults([{ output: [], isAnimating: false }]);
    setLoadingStatus([false]);
    finishAllDraftCreations(draftCreation.current);
  };

  const resultCache = useRef({});

  const {
    data,
    error: promptLoadError,
    isPending,
    isLoading,
  } = useQuery({
    queryKey: ["prompt-latest-version", id],
    queryFn: async () => {
      const res = await axios.get(endpoints.develop.runPrompt.getPrompt(id));
      return res.data;
    },
    gcTime: 0,
    staleTime: Infinity,
    retry: (failureCount, err) => {
      const status = err?.statusCode ?? err?.response?.status ?? err?.status;
      if (status === 403 || status === 404) return false;
      return failureCount < 2;
    },
    enabled: !isNewPromptDraft && selectedVersions.length <= 1,
    // CreatePrompt says these on the page; any other failure keeps its toast.
    meta: { errorHandled: (err) => promptAccessStateOf(err) !== null },
  });

  const promptAccessState = promptAccessStateOf(promptLoadError);

  const {
    data: compareVersionData,
    isPending: compareIsPending,
    isLoading: compareIsLoading,
  } = useQuery({
    queryKey: ["compare-versions", id],
    queryFn: async () =>
      axios.post(endpoints.develop.runPrompt.compareVersions(id), {
        versions: selectedVersions?.map(({ version }) => version),
      }),
    enabled: () => {
      const isEmptyAnyPrompt =
        prompts.length === 0 ||
        prompts.some(({ prompts }) => prompts.length === 0);
      return (
        !isNewPromptDraft && selectedVersions.length > 1 && isEmptyAnyPrompt
      );
    },
    select: (data) => data.data.result,
  });

  const resultSetter = useCallback(
    (versionIndex, resultIndex, chunk, status, outputFormat) => {
      setResultsByIndex(versionIndex, ({ output }) => {
        const cache = resultCache?.current?.[versionIndex]?.[resultIndex] ?? "";
        const existingResultData = output?.[resultIndex];

        // Create a NEW object instead of mutating the existing one.
        // AG Grid compares row object references to detect changes —
        // mutating in place keeps the same reference, so the grid
        // never re-renders the cell (even when text/status change).
        const updatedResult = existingResultData
          ? {
              ...existingResultData,
              text: existingResultData.text + cache + chunk,
              status,
              outputFormat,
            }
          : {
              id: getRandomId(),
              text: cache + chunk,
              status,
              outputFormat,
            };

        // Spread the array AND assign the new object at the index.
        // [...output] alone only creates a new array reference —
        // the objects inside are still the old references.
        const newResults = [...output];
        newResults[resultIndex] = updatedResult;

        if (resultCache?.current?.[versionIndex]) {
          resultCache.current[versionIndex][resultIndex] = "";
        }
        return {
          output: newResults,
          isAnimating: true,
        };
      });
    },
    [setResultsByIndex],
  );

  // const resultCacheSetter = (versionIndex, resultIndex, chunk) => {
  //   const versionCache = resultCache.current?.[versionIndex];
  //   if (versionCache) {
  //     resultCache.current[versionIndex][resultIndex] += chunk;
  //   } else {
  //     resultCache.current[versionIndex] = { [resultIndex]: chunk };
  //   }
  // };

  // const resultSetterThrottled = throttleWithElse(
  //   resultSetter,
  //   1000,
  //   resultCacheSetter,
  // );

  const getStreamingIds = useCallback((versions) => {
    return Object.entries(streamingIds.current || {}).reduce(
      (acc, [version, id]) => {
        // A version whose run is over keeps a null id: it has no session.
        if (id && versions.includes(version)) {
          acc.push(id);
        }
        return acc;
      },
      [],
    );
  }, []);

  const setStreamingIdForVersion = useCallback((version, id) => {
    streamingIds.current[version] = id;
  }, []);

  const pushStoppedIds = useCallback((id) => {
    stoppedIds.current.push(id);
  }, []);

  const closeSocketByIndex = useCallback(
    (index, { stopWaitingRun = true } = {}) => {
      // Stop Generating closes run-/compare- sockets; that also cancels a run
      // that is still waiting for its save and has no socket yet. A run that
      // replaces its own socket passes stopWaitingRun: false, so it never
      // cancels a later Run that is waiting for its save.
      const pendingTarget =
        stopWaitingRun && /^(?:run|compare)-(\d+)$/.exec(index);
      const target = pendingTarget ? Number(pendingTarget[1]) : null;
      const pendingRun =
        target !== null &&
        pendingRunsRef.current.get(
          runColumnKey(selectedVersionsRef.current[target], target),
        );
      if (pendingRun) pendingRun.stopped = true;
      const socket = activeSocketsRef.current[index];
      if (socket) {
        socket.onerror = null;
        socket.onclose = null;
        socket.onmessage = null;
        socket.close();
        delete activeSocketsRef.current[index];
      }
    },
    [],
  );

  const setWsData = useCallback(
    (event) => {
      // Surface backend-sent error frames before the loading gate — the
      // whole point is to interrupt a stuck run, so this must run when
      // compareIsLoading/isLoading is true.
      if (event?.type === "error") {
        // Skip late-arriving errors for runs the user already stopped
        // (mirrors the stoppedIds guard the streaming branch uses below).
        if (stoppedIds.current.includes(event?.session_uuid)) {
          return;
        }
        const message = event?.message || "Prompt run failed.";
        enqueueSnackbar(message, {
          variant: "error",
        });
        // The failure stays on the runs it ended, as a run that cannot
        // start keeps it (results[i].error), not only in a toast.
        const ended = loadingStatusRef.current || [];
        setResults((previous) =>
          previous.map((result, index) =>
            ended[index]
              ? { ...result, isAnimating: false, error: message }
              : result,
          ),
        );
        setLoadingStatus((d) => d.map(() => false));
        return;
      }

      if (compareIsLoading || isLoading) {
        return;
      }
      try {
        const wsData = event;
        const stoppedId = stoppedIds.current;

        if (
          wsData?.type !== "run_prompt" ||
          stoppedId.includes(wsData?.session_uuid)
        ) {
          return;
        }

        const version = wsData?.version;

        const versionIndexMapping = selectedVersions.reduce(
          (acc, version, index) => {
            acc[version.version] = index;
            return acc;
          },
          {},
        );

        const streamingStatus = wsData?.streaming_status;
        const resultIndex = wsData?.result_index;
        const noOfResult = wsData?.num_results;
        const sessionUuid = wsData?.session_uuid;
        const isStreamingIdMatched =
          streamingIds.current[version] === wsData?.session_uuid;

        let versionIndex = versionIndexMapping[version];

        if (!versionIndex && sessionUuid) {
          versionIndex = runningVersionIndexMapping.current[version];
        }

        const versionLoadingStatus = loadingStatusRef.current?.[versionIndex];

        if (!versionLoadingStatus) {
          // check if running event are coming from this version
          // if (
          //   streamingStatus === "running" &&
          //   versionIndexMapping[version] !== undefined &&
          //   !streamingIds.current[version]
          // ) {
          //   setLoadingStatusByIndex(versionIndexMapping[version], true);
          //   streamingIds.current[version] = wsData?.session_uuid;
          //   isStreamingIdMatched = true;

          //   // also set all result index after the current one to empty string
          //   setResultsByIndex(versionIndexMapping[version], (versionResult) => {
          //     if (!versionResult?.output) {
          //       return { ...versionResult };
          //     }

          //     const { output, ...rest } = versionResult;

          //     return { ...rest, output: output.slice(0, resultIndex + 1) };
          //   });
          // } else {
          //   return;
          // }
          return;
        }

        switch (streamingStatus) {
          case "process_started":
          case "started": {
            streamingIds.current[version] = wsData?.session_uuid;

            if (
              resultIndex > 0 &&
              (wsData?.output_format === "image" ||
                wsData?.output_format === "audio")
            ) {
              resultSetter(
                versionIndex,
                resultIndex,
                "",
                "started",
                wsData?.output_format,
              );
            }
            break;
          }
          case "running": {
            if (versionIndex === undefined) {
              break;
            }
            if (!isStreamingIdMatched) {
              break;
            }
            resultSetter(versionIndex, resultIndex, wsData?.chunk, "running");
            // IT-R5 G4 P3: a run that streams its steps (model and tool
            // calls) fills the structured `What the model did` panel as it
            // goes, instead of raw intermediate text.
            if (Array.isArray(wsData?.metadata?.steps)) {
              const m = wsData.metadata;
              setResultsByIndex(versionIndex, (prev) => ({
                ...prev,
                output: (prev?.output ?? []).map((opt, rIndex) =>
                  rIndex === resultIndex
                    ? {
                        ...opt,
                        metadata: {
                          ...(opt?.metadata ?? {}),
                          steps: m.steps,
                          tools: m.tools,
                          toolChoice: m.tool_choice,
                          request: m.request,
                        },
                      }
                    : opt,
                ),
              }));
            }
            break;
          }
          case "completed": {
            resultSetter(versionIndex, resultIndex, "", "completed");
            if (versionIndex === undefined || !isStreamingIdMatched) {
              break;
            }
            if (noOfResult === 1) {
              setLoadingStatusByIndex(versionIndex, false);
            }
            setResultsByIndex(versionIndex, ({ output }) => ({
              output: output.map((opt, rIndex) => {
                if (rIndex === resultIndex) {
                  return {
                    ...opt,
                    metadata: {
                      cost: wsData.metadata?.cost?.total_cost,
                      pricingSource: wsData.metadata?.cost?.pricing_source,
                      tokens: wsData.metadata?.usage?.total_tokens,
                      promptTokens: wsData.metadata?.usage?.prompt_tokens,
                      completionTokens:
                        wsData.metadata?.usage?.completion_tokens,
                      responseTime: wsData.metadata?.response_time,
                      responseTimeUnit: wsData.metadata?.response_time_unit,
                      steps: wsData.metadata?.steps,
                      tools: wsData.metadata?.tools,
                      toolChoice: wsData.metadata?.tool_choice,
                      request: wsData.metadata?.request,
                    },
                    outputFormat: wsData?.output_format,
                  };
                }
                return {
                  ...opt,
                };
              }),
              isAnimating: false,
            }));

            // One row of a run over several rows is done; the run goes on
            // under the same session until `all_completed`. Dropping the id
            // here left Stop Generating nothing to stop.
            if (noOfResult === 1) streamingIds.current[version] = null;
            queryClient.invalidateQueries({
              queryKey: ["prompt-versions", id],
            });
            break;
          }
          case "all_completed": {
            setLoadingStatus((d) => d.map(() => false));
            streamingIds.current[version] = null;
            runningVersionIndexMapping.current[version] = null;
            queryClient.invalidateQueries({
              queryKey: ["prompt-versions", id],
            });
            break;
          }
          case "error": {
            enqueueSnackbar(
              runRefusalToast(wsData?.error) || "Something went wrong",
              {
                variant: "error",
              },
            );
            resultSetter(versionIndex, resultIndex, wsData?.error, "error");
            if (versionIndex !== undefined) {
              setLoadingStatusByIndex(versionIndex, false);
            }
            streamingIds.current[version] = null;
            runningVersionIndexMapping.current[version] = null;
            queryClient.invalidateQueries({
              queryKey: ["prompt-versions", id],
            });
            break;
          }
          default:
            break;
        }
      } catch (err) {
        logger.error("Error parsing WebSocket data:", err);
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [
      setResultsByIndex,
      setLoadingStatusByIndex,
      selectedVersions,
      loadingStatus,
      enqueueSnackbar,
      resultSetter,
      compareIsLoading,
      isLoading,
      id,
    ],
  );

  useEffect(() => {
    if (!isNewPromptDraft) {
      return;
    }
    promptIdRef.current = "new";
    createDraftPromiseRef.current = null;
    // Read now: location.state is dropped once the selected versions are in
    // the URL, long before the first edit creates the draft.
    promptFolderRef.current = location.state?.promptFolder;
    setPromptName("");
    setSelectedVersions([
      {
        isDraft: true,
        version: "v1",
        lastSaved: null,
        isDefault: false,
        labels: [],
        originalTemplate: null,
        templateVersion: "v1",
        id: getRandomId(),
      },
    ]);
    setPrompts([
      {
        prompts: DefaultMessages.map((msg) => ({
          ...msg,
          id: getRandomId(),
        })),
        id: getRandomId(),
      },
    ]);
    setPlaceholders([[]]);
    setModelConfig([
      {
        id: getRandomId(),
        ...modelConfigDefault,
      },
    ]);
    setResults([
      {
        output: [],
        isAnimating: false,
        metadata: {},
        outputFormat: "string",
        id: getRandomId(),
      },
    ]);
    setVariableData({});
  }, [isNewPromptDraft]); // eslint-disable-line react-hooks/exhaustive-deps

  // What a page handed over in the router state (the window to open, the folder,
  // a row's values) is used once. useUrlState keeps that state when it writes
  // the address, so it is dropped here once the open version is in it: a reload,
  // Back or a switch of tabs must not apply it again.
  useEffect(() => {
    if (!location.state || !selectedVersions.length) return;
    navigate(
      { search: window.location.search },
      { replace: true, state: null },
    );
  }, [location.state, navigate, selectedVersions.length]);

  const ensurePromptDraft = useCallback(
    async (overrides = {}) => {
      if (promptIdRef.current && promptIdRef.current !== "new") {
        return promptIdRef.current;
      }
      if (createDraftPromiseRef.current) {
        return createDraftPromiseRef.current;
      }
      const promptFolder = promptFolderRef.current;
      const body = {
        ...createDraftPayload,
        ...(promptFolder &&
        promptFolder !== "all" &&
        promptFolder !== "my-templates"
          ? { prompt_folder: promptFolder }
          : {}),
        ...overrides,
      };
      const promise = axios
        .post(endpoints.develop.runPrompt.createPromptDraft, body)
        .then((res) => {
          const result = res?.data?.result || {};
          const rootTemplateId = result.root_template;
          if (!rootTemplateId) {
            throw new Error(
              "Prompt draft creation did not return a template id.",
            );
          }
          queryClient.invalidateQueries({ queryKey: ["folder-items"] });
          queryClient.invalidateQueries({ queryKey: ["prompt-templates"] });
          if (!mountedRef.current) {
            // The user left while the draft was being created. The save that
            // asked for it (and any queued behind it) still lands on this draft,
            // but no state or URL may change: a URL write from this page would
            // pull the user back to it.
            promptIdRef.current = rootTemplateId;
            return rootTemplateId;
          }
          if (promptIdRef.current !== "new") {
            // Another prompt was opened on this page meanwhile; leave it alone.
            return rootTemplateId;
          }
          promptIdRef.current = rootTemplateId;
          skipLatestLoadOnce.current = true;
          if (result.name && !overrides.name) {
            setPromptName((prev) => prev || result.name);
          }
          if (result.template_version) {
            setSelectedVersions((prev) => {
              if (!prev.length) return prev;
              const next = [...prev];
              next[0] = {
                ...next[0],
                version: result.template_version,
                templateVersion: result.template_version,
                originalTemplate: rootTemplateId,
                isDraft: true,
              };
              return next;
            });
          }
          // Keep the query string: `selected-versions` lives there, and dropping
          // it resets the columns. flushSync renders the new route before this
          // returns (the app's router runs without transitions, see main.jsx),
          // so a URL-state setter the caller runs next (e.g. Run marking the
          // column) resolves against the new path, not /create/new.
          flushSync(() => {
            navigate(
              {
                pathname: `/dashboard/workbench/create/${rootTemplateId}`,
                search: window.location.search,
              },
              { replace: true, state: location.state },
            );
          });
          return rootTemplateId;
        })
        .finally(() => {
          createDraftPromiseRef.current = null;
        });
      createDraftPromiseRef.current = promise;
      return promise;
    },
    [location.state, navigate, queryClient, setSelectedVersions],
  );

  useEffect(() => {
    if (!data) {
      return;
    }
    // Collapse already selected the remaining version; don't let latest overwrite it.
    if (skipLatestLoadOnce.current) {
      skipLatestLoadOnce.current = false;
      return;
    }
    const loadedVersion = selectedVersions?.[0]?.version;
    setPromptName(data?.name);
    setSelectedVersions([
      {
        isDraft: data?.is_draft,
        version: data?.version,
        lastSaved: data?.last_saved,
        isDefault: data?.is_default,
        labels: data?.labels || [],
        originalTemplate: data?.original_template || id,
        templateVersion: data?.template_version,
        id: getRandomId(),
      },
    ]);
    if (data?.is_draft && urlTab !== "Playground") {
      setCurrentTab("Playground");
    }

    // Load messages when the editor is empty or the fetched version differs from the
    // one already loaded. Guarding only on empty `prompts` left stale content from
    // another version in the editor after a switch; reloading on every `data` refetch
    // (rename/commit/tag invalidations) would clobber the current same-version editor.
    const isVersionSwitch = loadedVersion !== data?.version;
    if (
      data?.prompt_config?.[0]?.messages &&
      (!prompts?.[0]?.prompts?.length || isVersionSwitch)
    ) {
      const newPrompts = normalizeMessagesForLoad(
        data?.prompt_config?.[0]?.messages,
      ).map((prompt) => ({
        ...prompt,
        id: getRandomId(),
      }));
      setPromptsByIndex(0, { prompts: newPrompts, id: getRandomId() });
    }

    if (data?.prompt_config?.[0]?.placeholders && !placeholders?.[0]?.length) {
      const newPlaceholders = data?.prompt_config?.[0]?.placeholders || [];
      setPlaceholdersByIndex(0, newPlaceholders);
    }

    if (data?.placeholders) {
      setPlaceholderData(data.placeholders);
      setOriginalPlaceholderData(data.placeholders);
    }

    // Load variable_names from template
    if (data?.variable_names) {
      setVariableData(data.variable_names);
    }

    if (data?.prompt_config?.[0]?.configuration) {
      setModelConfigByIndex(0, {
        id: getRandomId(),
        ...modelConfigDefault,
        ...normalizeConfigurationForLoad(
          data?.prompt_config?.[0]?.configuration,
        ),
      });
      const savedFormat =
        data?.prompt_config?.[0]?.configuration?.template_format;
      setTemplateFormat(savedFormat || "mustache");
    }
    if (data?.output?.length && !results?.[0]?.output?.length) {
      setResultsByIndex(0, {
        output: data?.output?.map((opt, outputIdx) => ({
          id: getRandomId(),
          text: opt,
          metadata: {
            cost: data?.metadata?.[outputIdx]?.cost?.total_cost,
            pricingSource: data?.metadata?.[outputIdx]?.cost?.pricing_source,
            tokens: data?.metadata?.[outputIdx]?.usage?.total_tokens,
            promptTokens: data?.metadata?.[outputIdx]?.usage?.prompt_tokens,
            completionTokens:
              data?.metadata?.[outputIdx]?.usage?.completion_tokens,
            responseTime: data?.metadata?.[outputIdx]?.response_time,
            responseTimeUnit: data?.metadata?.[outputIdx]?.response_time_unit,
            steps: data?.metadata?.[outputIdx]?.steps,
            tools: data?.metadata?.[outputIdx]?.tools,
            toolChoice: data?.metadata?.[outputIdx]?.tool_choice,
            request: data?.metadata?.[outputIdx]?.request,
          },
          outputFormat: data?.prompt_config?.[0]?.configuration?.output_format,
        })),
        isAnimating: false,
      });
    }
  }, [data]);

  const { mutate: compareRun } = useMutation({
    mutationFn: async () => {
      // Create promises for all versions in parallel
      const promises = selectedVersions.map(
        async ({ version }, versionIndex) => {
          const socketKey = `compare-${versionIndex}`;
          closeSocketByIndex(socketKey, { stopWaitingRun: false });
          const connection = new AbortController();
          const pending = { close: () => connection.abort() };
          activeSocketsRef.current[socketKey] = pending;
          let promptStreamUrl;
          try {
            // Mint inside the per-version attempt, never once for the comparison.
            promptStreamUrl = await getPromptStreamUrl(connection.signal);
          } catch (error) {
            if (activeSocketsRef.current[socketKey] === pending) {
              delete activeSocketsRef.current[socketKey];
              setLoadingStatusByIndex(versionIndex, false);
            }
            return Promise.reject({ version, error });
          }
          return new Promise((resolve, reject) => {
            const comparePayload = {
              type: "run_template",
              template_id: promptIdRef.current,
              version: version,
              is_run: "prompt",
            };

            // @ts-ignore
            const socket = runPromptOverSocket({
              url: promptStreamUrl,
              payload: { ...comparePayload },
              onMessage: (data) => {
                const shouldShowCompleted =
                  data?.streaming_status === "all_completed";

                if (!shouldShowCompleted) {
                  setWsData(data);
                }

                if (data?.streaming_status === "all_completed") {
                  closeSocketByIndex(`compare-${versionIndex}`);
                  resolve({ version, data });
                }
              },
              onError: (err) => {
                closeSocketByIndex(`compare-${versionIndex}`);
                reject({ version, error: err });
              },
              onClose: (event) => {
                // Server-initiated auth-fail closes: settle the version's
                // Promise, clear its spinner, and surface the reason so
                // Promise.allSettled + the UI don't hang.
                const handled = handleAuthFailClose({
                  event,
                  cleanup: () => {
                    closeSocketByIndex(`compare-${versionIndex}`);
                    setLoadingStatusByIndex(versionIndex, false);
                  },
                  reject,
                  buildRejection: (reason) => ({ version, error: reason }),
                });
                if (handled) return;
                // Any other close also settles this version, so its spinner
                // stops and Promise.allSettled does not wait on it. The run is
                // not sent again. A version that already completed keeps its
                // result: rejecting a settled promise does nothing.
                setLoadingStatusByIndex(versionIndex, false);
                reject({
                  version,
                  error: "Connection closed before the run finished",
                });
              },
            });
            activeSocketsRef.current[`compare-${versionIndex}`] = socket;
          });
        },
      );

      // Wait for all versions to complete
      // eslint-disable-next-line no-useless-catch
      try {
        const results = await Promise.allSettled(promises);

        // Separate successful and failed results
        const successful = results
          .filter((r) => r.status === "fulfilled")
          .map((r) => r.value);

        const failed = results
          .filter((r) => r.status === "rejected")
          .map((r) => r.reason);

        if (failed.length > 0) {
          logger.info(`${failed.length} version(s) failed:`, failed);
        }

        return { successful, failed };
      } catch (err) {
        throw err;
      }
    },
    onSuccess: (results) => {
      for (const success of results.successful) {
        setWsData(success.data);
      }
    },
  });

  useEffect(() => {
    if (!compareVersionData) {
      return;
    }
    setPromptName(compareVersionData?.data?.[0].template_name);
    const newVersions = [];
    const newPrompts = [];
    const newResults = [];
    const newModelConfigs = [];
    const newPlaceholders = [];
    const newPlaceholdersData = {};
    const newVariableData = {};

    compareVersionData.data.forEach((version, _idx) => {
      newVersions.push({
        isDraft: version?.is_draft,
        version: version?.template_version,
        lastSaved: version?.updated_at,
        isDefault: version?.is_default,
        labels: version?.labels || [],
        originalTemplate: version?.original_template || id,
        templateVersion: version?.template_version,
        id: getRandomId(),
      });

      newPrompts.push({
        prompts: normalizeMessagesForLoad(
          version?.prompt_config_snapshot?.messages,
        ),
        id: getRandomId(),
      });

      if (version?.placeholders) {
        Object.assign(newPlaceholdersData, version?.placeholders);
      }

      // Populate the shared variable panel; base (first) version wins on conflicts.
      if (version?.variable_names) {
        for (const [key, value] of Object.entries(version.variable_names)) {
          if (!(key in newVariableData)) {
            newVariableData[key] = value;
          }
        }
      }

      newModelConfigs.push({
        id: getRandomId(),
        ...modelConfigDefault,
        ...normalizeConfigurationForLoad(
          version?.prompt_config_snapshot?.configuration,
        ),
      });

      const placeholderArray =
        version?.prompt_config_snapshot?.placeholders || [];
      newPlaceholders.push(placeholderArray);

      if (version?.output?.length) {
        newResults.push({
          output: version?.output?.map((opt, outputIdx) => ({
            id: getRandomId(),
            text: opt,
            metadata: {
              cost: version?.metadata?.[outputIdx]?.cost?.total_cost,
              pricingSource:
                version?.metadata?.[outputIdx]?.cost?.pricing_source,
              tokens: version?.metadata?.[outputIdx]?.usage?.total_tokens,
              promptTokens:
                version?.metadata?.[outputIdx]?.usage?.prompt_tokens,
              completionTokens:
                version?.metadata?.[outputIdx]?.usage?.completion_tokens,
              responseTime: version?.metadata?.[outputIdx]?.response_time,
              responseTimeUnit:
                version?.metadata?.[outputIdx]?.response_time_unit,
              steps: version?.metadata?.[outputIdx]?.steps,
              tools: version?.metadata?.[outputIdx]?.tools,
              toolChoice: version?.metadata?.[outputIdx]?.tool_choice,
              request: version?.metadata?.[outputIdx]?.request,
            },
            outputFormat:
              version?.prompt_config_snapshot?.configuration?.output_format,
          })),
          isAnimating: false,
        });
      }
    });

    setSelectedVersions(newVersions);
    setPrompts(newPrompts);
    setModelConfig(newModelConfigs);
    setResults(newResults);
    setPlaceholders(newPlaceholders);
    setPlaceholderData(newPlaceholdersData);
    setVariableData(newVariableData);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [compareVersionData]);

  const getSaveTemplatePayload = useCallback(
    (index, isRun) => {
      const currentConfig = { ...modelConfig[index] };
      delete currentConfig.id;
      const configuration = normalizeConfigurationForSave(currentConfig);
      // IT-R2 G4 P1: the playground's Tool choice (Auto · Required · a
      // tool) is sent as is; Auto when tools are attached and none is set.
      configuration["tool_choice"] =
        currentConfig?.tools?.length > 0
          ? currentConfig?.tool_choice || "auto"
          : "";
      configuration["template_format"] = templateFormat || "mustache";

      const selectedVersion = selectedVersions[index];

      const currentPrompts = prompts[index]?.prompts;

      const currentPlaceholders = placeholders[index] || [];

      const finalPlaceholders = currentPlaceholders.reduce((acc, name) => {
        acc[name] = placeholderData?.[name] || [];
        return acc;
      }, {});

      const finalVariables = getVariables(
        currentPrompts,
        variableDataRef.current,
        templateFormat,
      );

      const sanitizedMessages = currentPrompts?.map(({ id, ...rest }) => {
        return {
          role: rest.role,
          content: rest.content.map((con) => {
            if (con.type === "text") {
              return {
                ...con,
                text: sanitizeContent(con.text),
              };
            }
            return con;
          }),
        };
      });

      const sanitizedPlaceholders = currentPlaceholders || [];

      const payload = {
        name: promptName,
        variable_names: finalVariables,
        placeholders: finalPlaceholders,
        prompt_config: [
          {
            messages: sanitizedMessages,
            configuration: configuration,
            placeholders: sanitizedPlaceholders,
          },
        ],
      };
      payload["is_run"] = isRun ?? false;
      payload["evaluation_configs"] = [];
      payload["version"] = selectedVersion?.version;

      return payload;
    },
    [
      modelConfig,
      prompts,
      promptName,
      selectedVersions,
      placeholders,
      placeholderData,
      templateFormat,
    ],
  );

  const getRunTemplatePayload = useCallback(
    (index) => {
      const selectedVersion = selectedVersions[index];

      return {
        type: "run_template",
        // Not the route id: a Run on a new prompt creates its draft first, and
        // this can run before the route re-renders with the new id.
        template_id: promptIdRef.current,
        version: selectedVersion?.version,
        is_run: "prompt",
      };
    },
    [selectedVersions],
  );

  const pollPromptRunStatus = useCallback(
    async (index) => {
      const selectedVersion = selectedVersions[index];
      const startedAt = Date.now();
      let lastPayload = null;

      while (Date.now() - startedAt < PROMPT_RUN_STATUS_TIMEOUT_MS) {
        const response = await axios.get(
          endpoints.develop.runPrompt.getStatus(promptIdRef.current),
          {
            params: { template_version: selectedVersion?.version },
          },
        );
        lastPayload = unwrapApiPayload(response);
        const outputs = buildPromptRunOutput(lastPayload);
        const status = String(lastPayload?.status || "").toLowerCase();
        const errorMessage =
          lastPayload?.error_message ||
          lastPayload?.executions_result?.error_message;

        // Return only once the run has completed — the backend streams
        // partial output while status is still "running".
        if (status === "completed" && outputs.length > 0) {
          return lastPayload;
        }

        if (status === "failed" || errorMessage) {
          throw new Error(errorMessage || "Prompt run failed.");
        }

        await sleep(PROMPT_RUN_STATUS_INTERVAL_MS);
      }

      throw new Error(
        `Timed out waiting for prompt run output: ${JSON.stringify(lastPayload)}`,
      );
    },
    [selectedVersions],
  );

  const applyPromptRunStatus = useCallback(
    (index, runStatus) => {
      // A row the HTTP run refused (a template part that is not allowed)
      // shows as the stream shows it: an error result and the same line in
      // a toast.
      const output = buildPromptRunOutput(runStatus).map((result) =>
        isTemplateRefusal(result.text)
          ? { ...result, status: "error" }
          : result,
      );
      output
        .filter((result) => result.status === "error")
        .forEach((result) =>
          enqueueSnackbar(runRefusalToast(result.text), { variant: "error" }),
        );
      setResultsByIndex(index, {
        output,
        isAnimating: false,
      });
      setLoadingStatusByIndex(index, false);
      queryClient.invalidateQueries({
        queryKey: ["prompt-versions", id],
      });
    },
    [
      enqueueSnackbar,
      id,
      queryClient,
      setLoadingStatusByIndex,
      setResultsByIndex,
    ],
  );

  const runPromptTemplateOverHttp = useCallback(
    async ({ index, startRun }) => {
      if (startRun) {
        const payload = getSaveTemplatePayload(index, "prompt");
        // saveAndRun has saved every edit, so run the stored version, as the
        // socket does. For a committed version whose stored configuration has
        // fewer fields, sending this one would run a new draft instead, and
        // the poll below would show this version's old answer.
        delete payload.prompt_config;
        await axios.post(
          endpoints.develop.runPrompt.runTemplatePrompt(promptIdRef.current),
          payload,
        );
      }
      const runStatus = await pollPromptRunStatus(index);
      applyPromptRunStatus(index, runStatus);
      return runStatus;
    },
    [applyPromptRunStatus, getSaveTemplatePayload, pollPromptRunStatus],
  );

  const { mutateAsync: saveOrRunPromptTemplate } = useMutation({
    /**
     *
     * @param {Object} data
     * @returns
     */
    mutationFn: (data) => {
      const { isRun, index } = data;
      // A delayed or retried autosave only saves drafts. If the column now holds
      // a committed version (e.g. one restored from history), the backend would
      // write this content into the prompt's latest draft instead.
      if (!isRun && !selectedVersions[index]?.isDraft) {
        return Promise.resolve(null);
      }
      const payload = getSaveTemplatePayload(index, isRun);
      const post = (promptId) => postPrompt(promptId, payload);
      if (promptIdRef.current && promptIdRef.current !== "new") {
        return post(promptIdRef.current);
      }
      // A new prompt (/create/new) has no backend draft until its first save:
      // create it here (concurrent callers share one create-draft) and save to it.
      return ensurePromptDraft().then(post);
    },
  });

  const { mutate: runPromptTemplate } = useMutation({
    /**
     *
     * @param {Object} data
     * @returns
     */
    mutationFn: async ({ index }) => {
      const payload = getRunTemplatePayload(index);

      const socketKey = `run-${index}`;
      closeSocketByIndex(socketKey, { stopWaitingRun: false });
      const connection = new AbortController();
      const pending = { close: () => connection.abort() };
      activeSocketsRef.current[socketKey] = pending;
      let promptStreamUrl;
      try {
        // Each run/retry mints just before opening; waiting is not a URL failure.
        promptStreamUrl = await getPromptStreamUrl(connection.signal);
      } catch (error) {
        if (activeSocketsRef.current[socketKey] === pending) {
          delete activeSocketsRef.current[socketKey];
        }
        if (error?.name === "AbortError") throw error;
        return runPromptTemplateOverHttp({ index, startRun: true });
      }

      return new Promise((resolve, reject) => {
        let completed = false;
        let fallbackStarted = false;
        let receivedSocketMessage = false;
        let fallbackTimer = null;

        const clearFallbackTimer = () => {
          if (fallbackTimer) {
            clearTimeout(fallbackTimer);
            fallbackTimer = null;
          }
        };

        const fallbackToHttpPolling = async ({ startRun, reason }) => {
          if (completed || fallbackStarted) return;
          fallbackStarted = true;
          clearFallbackTimer();
          closeSocketByIndex(`run-${index}`);
          logger.warn(
            "Prompt stream unavailable; falling back to run polling.",
            {
              reason,
              startRun,
            },
          );
          try {
            const runStatus = await runPromptTemplateOverHttp({
              index,
              startRun,
            });
            completed = true;
            resolve(runStatus);
          } catch (error) {
            reject(error);
          }
        };

        fallbackTimer = setTimeout(() => {
          fallbackToHttpPolling({
            startRun: !receivedSocketMessage,
            reason: "prompt_stream_timeout",
          });
        }, PROMPT_RUN_SOCKET_FALLBACK_MS);

        // @ts-ignore
        try {
          const socket = runPromptOverSocket({
            url: promptStreamUrl,
            payload,
            onMessage: (data) => {
              if (!receivedSocketMessage) clearFallbackTimer();
              receivedSocketMessage = true;
              setWsData(data);
              if (data?.streaming_status === "all_completed") {
                completed = true;
                clearFallbackTimer();
                closeSocketByIndex(`run-${index}`);
                resolve(data);
              }
            },
            onError: (err) => {
              enqueueSnackbar(
                "Prompt stream connection failed. Falling back to status polling.",
                { variant: "warning" },
              );
              fallbackToHttpPolling({
                startRun: !receivedSocketMessage,
                reason: typeof err === "string" ? err : "prompt_stream_error",
              });
            },
            onClose: (event) => {
              // Server-initiated auth-fail closes: don't fall back to
              // polling a run that never started. Settle the Promise and
              // cancel the fallback timer.
              const handled = handleAuthFailClose({
                event,
                cleanup: () => {
                  completed = true;
                  clearFallbackTimer();
                  closeSocketByIndex(`run-${index}`);
                  setLoadingStatusByIndex(index, false);
                },
                reject,
              });
              if (handled) return;
              if (!completed) {
                fallbackToHttpPolling({
                  startRun: !receivedSocketMessage,
                  reason: "prompt_stream_closed",
                });
              }
            },
          });
          activeSocketsRef.current[`run-${index}`] = socket;
        } catch (error) {
          fallbackToHttpPolling({
            startRun: true,
            reason: error?.message || "prompt_stream_create_failed",
          });
        }
      });
    },
    onError: (error, variables) => {
      const index = variables?.index ?? 0;
      setLoadingStatusByIndex(index, false);
      // IT-R4 G4 P2: the failure stays in the output panel with Retry
      // (`Couldn't run: <reason>`), not only in a toast that fades.
      const reason =
        error?.response?.data?.result ??
        error?.response?.data?.detail ??
        error?.result ??
        error?.detail ??
        error?.message ??
        "the run did not start";
      setResultsByIndex(index, (previous) => ({
        ...previous,
        isAnimating: false,
        error: typeof reason === "string" ? reason : "the run did not start",
      }));
      enqueueSnackbar(runRefusalToast(error?.message) || "Prompt run failed.", {
        variant: "error",
      });
    },
  });

  const {
    isPending: isAddingDraft,
    mutateAsync: addDraftToPromptAsync,
    variables: draftRequest,
  } = useMutation({
    mutationFn: async ({ payload }) => {
      const resolvedId = await ensurePromptDraft();
      return axios.post(
        endpoints.develop.runPrompt.addDraftInPrompt(resolvedId),
        payload,
      );
    },
  });

  const debouncedSaveOrRunPromptTemplate = useDebouncedFunction(
    saveOrRunPromptTemplate,
    500,
    (args) => args[0].index,
  );

  // Saves one column's edit. A committed version is never edited: its edit
  // goes to ONE new draft, which the effect below makes once React has
  // applied the edit. Making it here would read the column from this render,
  // so edits that land together before a re-render (Quill replaces a
  // selection as a delete and then an insert) would each see the version
  // still committed and each make a draft, the first from an empty editor.
  // Returns true when it queued a draft; the caller then shows the column
  // as a draft that has no version yet.
  const saveEdit = (index) => {
    const currentVersion = selectedVersions[index];
    if (!currentVersion) return false;
    const pending = draftCreation.current.get(currentVersion.id);

    if (pending) {
      // A queued draft is made from the editor as it is after this edit;
      // one already being made gets this edit saved into it afterwards.
      if (pending.status === "creating") pending.dirty = true;
      return false;
    }

    if (currentVersion.isDraft) {
      if (currentVersion.version) {
        debouncedSaveOrRunPromptTemplate({ index, isRun: false });
      }
      return false;
    }

    startDraftCreation(
      draftCreation.current,
      currentVersion.id,
      currentVersion,
    );
    return true;
  };

  const saveAndDraft = (index) => {
    if (saveEdit(index)) {
      setSelectedVersionByIndex(index, (p) => ({
        ...p,
        isDraft: true,
        version: null,
      }));
    }
  };

  const saveAndDraftAll = useCallback(
    (saveDraftIndexes) => {
      const indexesToRun = saveDraftIndexes?.length
        ? saveDraftIndexes
        : selectedVersions.map((_, idx) => idx);

      const queued = indexesToRun.filter((index) => saveEdit(index));

      if (queued.length && mountedRef.current) {
        setSelectedVersions((pre) =>
          pre.map((version, idx) =>
            queued.includes(idx)
              ? { ...version, isDraft: true, version: null }
              : version,
          ),
        );
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [debouncedSaveOrRunPromptTemplate, selectedVersions, setSelectedVersions],
  );

  const createDrafts = async (drafts) => {
    const pending = draftCreation.current;
    drafts.forEach(({ entry }) => {
      entry.status = "creating";
    });
    let created;
    let requestError;
    try {
      // @ts-ignore
      const res = await addDraftToPromptAsync({
        payload: { new_prompts: drafts.map(({ prompt }) => prompt) },
        // Keep column IDs local. A blur can start this save during a Run click.
        variableDraftIds: drafts
          .map(({ entry }) => entry.columnId)
          .filter((id) => editedVariableColumns.current.has(id)),
      });
      created = res?.data?.result;
    } catch (error) {
      requestError = error;
    }

    drafts.forEach(({ entry }, i) => {
      const { columnId, from } = entry;
      entry.saveOnExit?.(created?.[i]?.template_version);
      if (pending.get(columnId) !== entry) return;
      if (!mountedRef.current || promptIdRef.current !== id) {
        finishDraftCreation(pending, columnId);
        return;
      }

      const newVersion = created?.[i];
      entry.version = newVersion?.template_version;
      // Resolve the target against the latest selection, not the index used
      // to build the request. A removed/restored column must never be revived.
      setSelectedVersions((previous) =>
        previous.map((column) => {
          if (column?.id !== columnId || !isUnversionedDraft(column))
            return column;
          if (!entry.version) {
            return from
              ? { ...column, isDraft: from.isDraft, version: from.version }
              : column;
          }
          return {
            ...column,
            version: entry.version,
            lastSaved: newVersion.updated_at,
            isDefault: newVersion.is_default,
            isDraft: newVersion.is_draft,
          };
        }),
      );
      if (!entry.version) {
        const error = requestError || new Error("Prompt save failed.");
        logger.error("Couldn't make a draft for the edit", error);
        finishDraftCreation(pending, columnId, error);
      }
    });
  };

  const draftPrompt = (index) => {
    const payload = getSaveTemplatePayload(index, false);
    return {
      variable_names: payload.variable_names,
      prompt_config: payload.prompt_config,
      evaluation_configs: [],
    };
  };

  // Create each queued draft from this render's editor, including any edits
  // made in the same event. Release waiting runs only once the new version is
  // rendered, so the run and autosave mutations use it in their payloads.
  useEffect(() => {
    const pending = draftCreation.current;
    const queued = [];
    for (const [columnId, entry] of pending) {
      const index = selectedVersions.findIndex(
        (column) => column?.id === columnId,
      );
      const column = selectedVersions[index];
      if (column && entry.version && column.version === entry.version) {
        if (entry.dirty)
          debouncedSaveOrRunPromptTemplate({ index, isRun: false });
        finishDraftCreation(pending, columnId);
      } else if (!isUnversionedDraft(column)) {
        finishDraftCreation(pending, columnId);
      } else if (entry.status === "queued") {
        queued.push({ entry, prompt: draftPrompt(index) });
      }
    }
    if (queued.length) void createDrafts(queued);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedVersions]);

  // Auto-save when user changes template format (skip initial load from API).
  const templateFormatUserChanged = useRef(false);
  useEffect(() => {
    if (!templateFormatUserChanged.current) return;
    saveAndDraftAll();
    templateFormatUserChanged.current = false;
  }, [templateFormat]); // eslint-disable-line react-hooks/exhaustive-deps

  const onRestoreVersion = (version) => {
    editedVariableColumns.current.delete(selectedVersions[0]?.id);
    finishDraftCreation(draftCreation.current, selectedVersions[0]?.id);
    setSelectedVersionByIndex(0, (prev) => {
      return {
        ...prev,
        isDraft: version?.is_draft,
        version: version?.template_version,
        lastSaved: version?.created_at,
        isDefault: version?.is_default,
      };
    });

    const newPrompts = normalizeMessagesForLoad(
      version?.prompt_config_snapshot?.messages,
    ).map((rest) => ({
      ...rest,
      id: getRandomId(),
    }));

    setPrompts([{ prompts: newPrompts, id: getRandomId() }]);

    // Load variable_names from template
    if (version?.variable_names) {
      setVariableData(version.variable_names);
    }

    const newPlaceholders = version?.prompt_config_snapshot?.placeholders || [];

    setPlaceholders([newPlaceholders]);

    setModelConfig([
      {
        id: getRandomId(),
        ...(normalizeConfigurationForLoad(
          version?.prompt_config_snapshot?.configuration,
        ) || {
          ...modelConfigDefault,
        }),
      },
    ]);

    setResults([
      {
        output: version?.output?.map((opt, index) => ({
          id: getRandomId(),
          text: opt,
          metadata: {
            cost: version?.metadata?.[index]?.cost?.total_cost,
            pricingSource: version?.metadata?.[index]?.cost?.pricing_source,
            tokens: version?.metadata?.[index]?.usage?.total_tokens,
            promptTokens: version?.metadata?.[index]?.usage?.prompt_tokens,
            completionTokens:
              version?.metadata?.[index]?.usage?.completion_tokens,
            responseTime: version?.metadata?.[index]?.response_time,
            responseTimeUnit: version?.metadata?.[index]?.response_time_unit,
            steps: version?.metadata?.[index]?.steps,
            tools: version?.metadata?.[index]?.tools,
            toolChoice: version?.metadata?.[index]?.tool_choice,
            request: version?.metadata?.[index]?.request,
          },
          outputFormat:
            version?.prompt_config_snapshot?.configuration?.output_format,
        })),
        isAnimating: false,
        id: getRandomId(),
      },
    ]);
  };

  // options-truth L3 G8 P5: `Open in Prompts` from a run card carries the
  // card's version (`?version=V3`); once the latest load lands, open that
  // version (its messages, model and tools) instead of the latest one.
  const { search: locationSearch } = useLocation();
  const openVersionRef = useRef(
    new URLSearchParams(locationSearch).get("version"),
  );
  useEffect(() => {
    const want = openVersionRef.current;
    if (!want || !data) return;
    openVersionRef.current = null;
    if (sameVersionName(data?.version, want)) {
      setVersionSettled(true);
      return;
    }
    let cancelled = false;
    axios
      .get(endpoints.develop.runPrompt.getPromptVersions(), {
        // Ask for this version by name: the list is paged, so an older
        // version may not be on its first page.
        params: {
          template_id: id,
          template_version: `v${want.replace(/^v/i, "")}`,
          page: 1,
        },
      })
      .then((res) => {
        const hit = (res?.data?.results ?? []).find((v) =>
          sameVersionName(v?.template_version, want),
        );
        if (cancelled) return;
        if (!hit) {
          enqueueSnackbar(
            `Version ${want} was not found. Showing the latest version.`,
            { variant: "warning" },
          );
          setVersionSettled(true);
          return;
        }
        // Keep the values already typed for the variables this version uses.
        const saved = hit.variable_names;
        const names = Array.isArray(saved) ? saved : Object.keys(saved ?? {});
        onRestoreVersion({ ...hit, variable_names: undefined });
        if (names.length)
          setVariableData((cur) =>
            Object.fromEntries(
              names.map((n) => {
                const typed = cur?.[n];
                const has = Array.isArray(typed)
                  ? typed.some((x) => String(x ?? "") !== "")
                  : String(typed ?? "") !== "";
                return [
                  n,
                  has ? typed : (!Array.isArray(saved) && saved?.[n]) || [""],
                ];
              }),
            ),
          );
        setVersionSettled(true);
      })
      .catch((e) => {
        logger.error("Couldn't open the version", e);
        setVersionSettled(true);
      });
    return () => {
      cancelled = true;
      // The restore is skipped; a pending prefill still applies to what
      // is loaded rather than never.
      setVersionSettled(true);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data, id]);

  const addToCompare = async () => {
    if (selectedVersions.length === 3) {
      enqueueSnackbar("You can only compare 3 prompts at a time", {
        variant: "info",
      });
      return;
    }

    const newIndex = selectedVersions.length;

    // FA-PROMPTS-05: the new column starts as an unsaved draft copy of the
    // open version (index 0, the one the header shows): its messages and
    // model settings, under new ids and a new draft version.
    // With nothing loaded yet it starts empty, as before.
    const hasBase = Boolean(prompts[0]?.prompts?.length);
    const baseMessages = hasBase ? prompts[0].prompts : DefaultMessages;
    const baseConfig = hasBase
      ? { ...(modelConfig[0] || modelConfigDefault) }
      : { ...modelConfigDefault };
    delete baseConfig.id;
    const basePayload = hasBase ? getSaveTemplatePayload(0, false) : null;

    setPromptsByIndex(newIndex, {
      prompts: baseMessages.map((message) => ({
        ...message,
        content: Array.isArray(message.content)
          ? message.content.map((block) => ({ ...block }))
          : message.content,
        id: getRandomId(),
      })),
      id: getRandomId(),
    });

    setPlaceholdersByIndex(
      newIndex,
      hasBase ? [...(placeholders[0] || [])] : [],
    );

    setModelConfigByIndex(newIndex, {
      ...baseConfig,
      id: getRandomId(),
    });

    setResultsByIndex(newIndex, {
      output: [],
      isAnimating: false,
      id: getRandomId(),
      outputFormat: "string",
    });

    const versionId = getRandomId();

    const versionObject = {
      isDraft: true,
      version: null,
      lastSaved: new Date().toISOString(),
      isDefault: false,
      id: versionId,
    };

    setSelectedVersions((pre) => {
      const existing = [...pre];

      existing[newIndex] = {
        ...versionObject,
      };
      return existing;
    });

    // Only the copy's content goes to the new draft; never the open
    // version's name or version, so saving it cannot overwrite the original.
    const entry = startDraftCreation(draftCreation.current, versionId);
    await createDrafts([
      {
        entry,
        prompt: basePayload
          ? {
              variable_names: basePayload.variable_names,
              prompt_config: basePayload.prompt_config,
              evaluation_configs: [],
            }
          : {
              variable_names: {},
              prompt_config: [
                {
                  messages: [...DefaultMessages],
                  configuration: { ...modelConfigDefault },
                },
              ],
              evaluation_configs: [],
            },
      },
    ]);
  };

  const applyCompare = (newCompareVersions) => {
    const newVersions = [];
    const newPrompts = [];
    const newPlaceholders = [];
    const newResults = [];
    const newModelConfigs = [];
    const addedVariableData = {};

    newCompareVersions.forEach((eachCompareVersions) => {
      newVersions.push({
        isDraft: eachCompareVersions.is_draft,
        version: eachCompareVersions.template_version,
        lastSaved: eachCompareVersions.updated_at,
        isDefault: eachCompareVersions.is_default,
        labels: eachCompareVersions.labels || [],
        id: getRandomId(),
      });

      newPrompts.push({
        prompts: normalizeMessagesForLoad(
          eachCompareVersions.prompt_config_snapshot.messages,
        ),
        id: getRandomId(),
      });

      if (eachCompareVersions?.variable_names) {
        Object.assign(addedVariableData, eachCompareVersions.variable_names);
      }

      const placeholderArray =
        eachCompareVersions.prompt_config_snapshot.placeholders || [];
      newPlaceholders.push(placeholderArray);

      newModelConfigs.push({
        id: getRandomId(),
        ...modelConfigDefault,
        ...normalizeConfigurationForLoad(
          eachCompareVersions.prompt_config_snapshot.configuration,
        ),
      });

      newResults.push({
        output: eachCompareVersions.output?.map((opt) => ({
          id: getRandomId(),
          text: opt,
          // audio:
          //   "https://fi-content-dev.s3.ap-south-1.amazonaws.com/tempcust/bbcb733d-5209-4710-8981-21d12bc1260a",
        })),
        isAnimating: false,
      });
    });

    // The open version stays the first pane only when it holds content: an
    // empty draft (one an earlier edit left behind) never joins on its own,
    // so Compare shows just the versions picked in History.
    const keepOpen = !(
      selectedVersions[0]?.isDraft && isEmptyPrompt.includes(0)
    );
    const withOpen = (added) => (e) => (keepOpen ? [e[0], ...added] : added);

    setSelectedVersions(withOpen(newVersions));
    setPrompts(withOpen(newPrompts));
    setPlaceholders(withOpen(newPlaceholders));
    setModelConfig(withOpen(newModelConfigs));
    setResults(withOpen(newResults));
    setLoadingStatus((previous) =>
      withOpen(newVersions.map(() => false))(previous),
    );
    // Merge added versions' variables into the shared panel; base (index 0) wins on conflicts.
    setVariableData((prev) =>
      keepOpen ? { ...addedVariableData, ...prev } : addedVariableData,
    );
  };

  const removeFromCompare = (index) => {
    closeSocketByIndex(`compare-${index}`);
    closeSocketByIndex(`run-${index}`);
    setSelectedVersions((pre) => {
      const newPre = [...pre];
      newPre.splice(index, 1);
      // Collapsing to one version re-enables getPrompt(latest); skip that load.
      if (newPre.length === 1) {
        skipLatestLoadOnce.current = true;
      }
      return newPre;
    });
    setPrompts((pre) => {
      const newPre = [...pre];
      newPre.splice(index, 1);
      return newPre;
    });
    setPlaceholders((pre) => {
      const newPre = [...pre];
      newPre.splice(index, 1);
      return newPre;
    });
    setResults((pre) => {
      const newPre = [...pre];
      newPre.splice(index, 1);
      return newPre;
    });
    setModelConfig((pre) => {
      const newPre = [...pre];
      newPre.splice(index, 1);
      return newPre;
    });
    setLoadingStatus((pre) => {
      const newPre = [...pre];
      newPre.splice(index, 1);
      return newPre;
    });
    finishDraftCreation(draftCreation.current, selectedVersions[index]?.id);
  };

  const flushInlineVariables = () => {
    if (pendingVariableCommits.size) {
      flushSync(() => pendingVariableCommits.forEach((commit) => commit()));
    }
  };

  const saveAndRun = async (index) => {
    flushInlineVariables();
    const targets =
      index === undefined ? selectedVersions.map((_, idx) => idx) : [index];
    // A failed creation restores the committed version. Retry with the
    // displayed variables before allowing Run to use that column.
    const retry = targets.filter((i) => {
      const column = selectedVersionsRef.current[i];
      return (
        column &&
        !column.isDraft &&
        editedVariableColumns.current.has(column.id)
      );
    });
    if (retry.length) saveAndDraftAll(retry);
    const promptId = await ensurePromptDraft();
    const columns = targets.map((target) => selectedVersions[target]);
    if (!columns.length || columns.some((column) => !column)) return;
    const keys = columns.map((column, i) => runColumnKey(column, targets[i]));
    if (index === undefined) {
      setLoadingStatus(selectedVersions.map(() => true));
    } else {
      setLoadingStatusByIndex(index, true);
    }

    // Runs carry only a version: the backend must have the latest saved model.
    const run = { stopped: false };
    const pending = pendingRunsRef.current;
    keys.forEach((key) => pending.set(key, run));
    const owns = (key) => pending.get(key) === run;
    const creating = columns.map((column) =>
      draftCreation.current.get(column.id),
    );
    // Keep the click-time positions, allowing only the draft the user was
    // already editing to replace the version in a Run's target column.
    const columnsChanged = (current) =>
      current.length !== selectedVersions.length ||
      targets.some((target, i) => {
        const column = current[target];
        const expectedVersion = creating[i]
          ? creating[i].version
          : columns[i].version;
        return (
          runColumnKey(column, target) !== keys[i] ||
          (creating[i] && !expectedVersion) ||
          column?.version !== expectedVersion
        );
      });
    let saveError = null;
    try {
      if (creating.some(Boolean)) {
        await Promise.all(
          creating.filter(Boolean).map(async (entry) => {
            const error = await entry.promise;
            if (error) throw error;
          }),
        );
      }
      // Edits typed while a save is in flight queue another save of the same
      // draft; flush until none is left, so the run includes what the user sees.
      while (
        !run.stopped &&
        mountedRef.current &&
        promptIdRef.current === promptId &&
        keys.every(owns) &&
        !columnsChanged(selectedVersionsRef.current)
      ) {
        flushInlineVariables();
        const busy = targets.filter((target) =>
          debouncedSaveOrRunPromptTemplate.isPending(target),
        );
        if (!busy.length) break;
        await Promise.all(
          busy.map((target) => debouncedSaveOrRunPromptTemplate.flush(target)),
        );
      }
    } catch (error) {
      saveError = error;
    }
    // A later Run on one of these columns owns it now and keeps its spinner.
    const owned = keys.filter(owns);
    owned.forEach((key) => pending.delete(key));
    if (!mountedRef.current || promptIdRef.current !== promptId) return;
    const current = selectedVersionsRef.current;
    const changed = columnsChanged(current);
    const superseded = owned.length < keys.length;
    if (!changed && targets.some((target) => !current[target]?.version)) {
      saveError ||= new Error("Prompt save failed.");
    }
    if (saveError || run.stopped || superseded || changed) {
      owned.forEach((key) => {
        const column = current.findIndex(
          (version, i) => runColumnKey(version, i) === key,
        );
        if (column !== -1) setLoadingStatusByIndex(column, false);
      });
    }
    if (run.stopped || superseded) return;
    if (saveError) {
      // The app's MutationCache handler already toasts HTTP errors with a body,
      // except a rate limit, which it leaves to the caller.
      if (
        !saveError?.result ||
        saveError?.statusCode == RESPONSE_CODES.LIMIT_REACHED
      ) {
        enqueueSnackbar(saveError?.message || "Prompt save failed.", {
          variant: "error",
        });
      }
      return;
    }
    if (changed) {
      enqueueSnackbar("The prompt changed while saving. Run it again.", {
        variant: "info",
      });
      return;
    }

    keys.forEach((key) => editedVariableColumns.current.delete(key));
    // If no index we run all
    if (index === undefined) {
      runningVersionIndexMapping.current = current.reduce(
        (acc, version, index) => {
          acc[version.version] = index;
          return acc;
        },
        {},
      );
      // Functional update: do not revert column changes made during the save.
      setSelectedVersions((current) =>
        current.map((version) => {
          if (!version.isDraft) {
            return { ...version };
          }
          return {
            ...version,
            isDraft: false,
          };
        }),
      );
      setResults(
        selectedVersions?.map(() => ({ output: [], isAnimating: true })),
      );
      if (selectedVersions.length > 1) {
        compareRun();
      } else {
        runPromptTemplate({ isRun: true, index: 0 });
      }
      return;
    }

    setResultsByIndex(index, {
      output: [],
      isAnimating: true,
      outputFormat: "string",
    });
    setSelectedVersionByIndex(index, (pre) => {
      runningVersionIndexMapping.current = {
        ...(runningVersionIndexMapping.current || {}),
        [pre.version]: index,
      };
      if (!pre.isDraft) {
        return { ...pre };
      }
      return { ...pre, isDraft: false };
    });

    runPromptTemplate({ isRun: true, index });
  };

  const setVariableDataModified = useCallback(
    (update) => {
      if (!isNewPromptDraft && promptIdRef.current !== id) return;
      // Several rows can commit before React renders. Merge each into the
      // previous edit, including any columns and extra rows from the drawer.
      const next =
        typeof update === "function" ? update(variableDataRef.current) : update;
      variableDataRef.current = next;
      if (mountedRef.current) setVariableData(next);
      const saveDraftIndexes = prompts.reduce(
        (acc, { prompts: currentPrompts }, i) => {
          const finalVariables = getVariables(
            currentPrompts,
            next,
            templateFormat,
          );
          if (Object.keys(finalVariables).length) {
            const column = selectedVersionsRef.current[i];
            if (column) editedVariableColumns.current.add(column.id);
            acc.push(i);
          }
          return acc;
        },
        [],
      );

      saveAndDraftAll(saveDraftIndexes);
    },
    [id, isNewPromptDraft, saveAndDraftAll, prompts, templateFormat],
  );

  const setPlaceholdersDataModified = useCallback(
    (data) => {
      setPlaceholderData(data);
    },
    [setPlaceholderData],
  );

  const submitPlaceholders = useCallback(() => {
    const saveDraftIndexes = prompts.map((_, i) => i);
    saveAndDraftAll(saveDraftIndexes);
  }, [prompts, saveAndDraftAll]);

  return (
    <PromptWorkbenchContext.Provider
      value={{
        prompts,
        placeholders,
        currentTab,
        setCurrentTab,
        versionHistoryOpen,
        setVersionHistoryOpen,
        modelConfig,
        variableDrawerOpen,
        setVariableDrawerOpen,
        pendingVariableCommits,
        variableData,
        setVariableData: setVariableDataModified,
        placeholderData,
        setPlaceholderData: setPlaceholdersDataModified,
        originalPlaceholderData,
        setOriginalPlaceholderData,
        submitPlaceholders,
        valuesChanged,
        setValuesChanged,
        promptGeneratingStatus: loadingStatus,
        results,
        selectedVersions,
        setSelectedVersionByIndex,
        onRestoreVersion,
        openSelectModel,
        setOpenSelectModel,
        reset,
        loadingPrompt:
          (isLoading && isPending) || (compareIsLoading && compareIsPending),
        promptName,
        setPromptName,
        setPromptsByIndex: (index, valueOrUpdater) => {
          setPromptsByIndex(index, valueOrUpdater);
          saveAndDraft(index);
        },
        setPlaceholdersByIndex: (index, valueOrUpdater) => {
          setPlaceholdersByIndex(index, valueOrUpdater);
          saveAndDraft(index);
        },
        setModelConfigByIndex: (index, valueOrUpdater, options = {}) => {
          setModelConfigByIndex(index, valueOrUpdater);
          if (!options?.skipSave) {
            saveAndDraft(index);
          }
        },
        addToCompare,
        saveAndRun,
        setPrompts: (values, skipIndex) => {
          setPrompts(values);
          const saveDraftIndexes = selectedVersions.reduce((acc, _, idx) => {
            if (idx !== skipIndex) {
              acc.push(idx);
            }
            return acc;
          }, []);
          saveAndDraftAll(saveDraftIndexes);
        },
        setPlaceholders: (values, skipIndex) => {
          setPlaceholders(values);
          const saveDraftIndexes = selectedVersions.reduce((acc, _, idx) => {
            if (idx !== skipIndex) {
              acc.push(idx);
            }
            return acc;
          }, []);
          saveAndDraftAll(saveDraftIndexes);
        },
        removeFromCompare,
        isImportDatasetDrawerOpen,
        setImportDatasetDrawerOpen,
        applyCompare,
        isEmptyPrompt,
        setLoadingStatusByIndex,
        setLoadingStatus,
        isAddingDraft,
        variableDraftIds: isAddingDraft ? draftRequest?.variableDraftIds : [],
        getStreamingIds,
        setStreamingIdForVersion,
        pushStoppedIds,
        closeSocketByIndex,
        setModelConfig,
        ensurePromptDraft,
        isNewPromptDraft,
        promptAccessState,
        templateFormat,
        setTemplateFormat: (v) => {
          templateFormatUserChanged.current = true;
          setTemplateFormat(v);
        },
      }}
    >
      {children}
    </PromptWorkbenchContext.Provider>
  );
};

WorkbenchProvider.propTypes = {
  children: PropTypes.any,
};

export default WorkbenchProvider;
