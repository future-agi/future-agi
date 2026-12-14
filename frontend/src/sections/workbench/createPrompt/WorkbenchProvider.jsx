import React, {
  useCallback,
  useEffect,
  useMemo,
  useState,
  useRef,
} from "react";
import { flushSync } from "react-dom";
import PropTypes from "prop-types";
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
  getVariables,
  handleAuthFailClose,
  normalizeConfigurationForLoad,
  normalizeConfigurationForSave,
  normalizeMessagesForLoad,
  runPromptOverSocket,
} from "./common";
import logger from "src/utils/logger";
import { usePromptStreamUrl } from "src/sections/workbench/createPrompt/hooks/usePromptStreamUrl";

const PROMPT_RUN_SOCKET_FALLBACK_MS = 10000;
const PROMPT_RUN_STATUS_TIMEOUT_MS = 120000;
const PROMPT_RUN_STATUS_INTERVAL_MS = 2500;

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
          tokens: metadata?.usage?.total_tokens,
          responseTime: metadata?.response_time,
        },
        outputFormat,
      };
    });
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
  const mountedRef = useRef(false);
  // Column index -> the Run click waiting on that column's save. Stop marks
  // that click stopped; a later Run on the same column takes the column over.
  const pendingRunsRef = useRef(new Map());

  const unsavedDrafts = useRef({});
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
    [],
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

  // Singular global states
  const [versionHistoryOpen, setVersionHistoryOpen] = useState(false);
  const [variableDrawerOpen, setVariableDrawerOpen] = useState(false);
  const [isImportDatasetDrawerOpen, setImportDatasetDrawerOpen] =
    useState(false);
  const [variableData, setVariableData] = useState({});
  const [promptName, setPromptName] = useState("");
  const [openSelectModel, setOpenSelectModel] = useState(null);
  const [valuesChanged, setValuesChanged] = useState(false);
  const [templateFormat, setTemplateFormat] = useState("mustache");
  const stoppedIds = useRef([]);
  const runningVersionIndexMapping = useRef({});
  const activeSocketsRef = useRef({});
  // Skip the next getPrompt(latest) load when collapsing compare -> single.
  const skipLatestLoadOnce = useRef(false);
  const promptStreamUrl = usePromptStreamUrl();

  // Close all active sockets on unmount to prevent leaks
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      Object.values(activeSocketsRef.current).forEach((s) => s?.close());
      activeSocketsRef.current = {};
    };
  }, []);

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
    unsavedDrafts.current = {};
  };

  const resultCache = useRef({});

  const { data, isPending, isLoading } = useQuery({
    queryKey: ["prompt-latest-version", id],
    queryFn: async () => {
      const res = await axios.get(endpoints.develop.runPrompt.getPrompt(id));
      return res.data;
    },
    gcTime: 0,
    staleTime: Infinity,
    enabled: !isNewPromptDraft && selectedVersions.length <= 1,
  });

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
        if (versions.includes(version)) {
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

  const closeSocketByIndex = useCallback((index) => {
    // Stop Generating closes run-/compare- sockets; that also cancels a run that
    // is still waiting for its save and has no socket yet.
    const pendingTarget = /^(?:run|compare)-(\d+)$/.exec(index);
    const pendingRun =
      pendingTarget && pendingRunsRef.current.get(Number(pendingTarget[1]));
    if (pendingRun) pendingRun.stopped = true;
    const socket = activeSocketsRef.current[index];
    if (socket) {
      socket.onerror = null;
      socket.onclose = null;
      socket.onmessage = null;
      socket.close();
      delete activeSocketsRef.current[index];
    }
  }, []);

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
        enqueueSnackbar(event?.message || "Prompt run failed.", {
          variant: "error",
        });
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

        const versionLoadingStatus = loadingStatus[versionIndex];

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
                      tokens: wsData.metadata?.usage?.total_tokens,
                      responseTime: wsData.metadata?.response_time,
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

            streamingIds.current[version] = null;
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
            enqueueSnackbar(wsData?.error || "Something went wrong", {
              variant: "error",
            });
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

  const ensurePromptDraft = useCallback(
    async (overrides = {}) => {
      if (promptIdRef.current && promptIdRef.current !== "new") {
        return promptIdRef.current;
      }
      if (createDraftPromiseRef.current) {
        return createDraftPromiseRef.current;
      }
      const promptFolder = location?.state?.promptFolder;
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
          // returns, so a URL-state setter the caller runs next (e.g. Run marking
          // the column) resolves against the new path, not /create/new.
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
    if (data?.is_draft) {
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
            tokens: data?.metadata?.[outputIdx]?.usage?.total_tokens,
            responseTime: data?.metadata?.[outputIdx]?.response_time,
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
      const promises = selectedVersions.map(({ version }, versionIndex) => {
        return new Promise((resolve, reject) => {
          const comparePayload = {
            type: "run_template",
            template_id: id,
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
      });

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
              tokens: version?.metadata?.[outputIdx]?.usage?.total_tokens,
              responseTime: version?.metadata?.[outputIdx]?.response_time,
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
      configuration["tool_choice"] =
        currentConfig?.tools?.length > 0 ? "auto" : "";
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
        variableData,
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
      variableData,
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
      const output = buildPromptRunOutput(runStatus);
      setResultsByIndex(index, {
        output,
        isAnimating: false,
      });
      setLoadingStatusByIndex(index, false);
      queryClient.invalidateQueries({
        queryKey: ["prompt-versions", id],
      });
    },
    [id, queryClient, setLoadingStatusByIndex, setResultsByIndex],
  );

  const runPromptTemplateOverHttp = useCallback(
    async ({ index, startRun }) => {
      if (startRun) {
        const payload = getSaveTemplatePayload(index, "prompt");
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
      // An unsaved prompt has no name yet; let the backend keep the draft's own.
      if (!payload.name) delete payload.name;
      const post = (promptId) =>
        axios.post(
          endpoints.develop.runPrompt.runTemplatePrompt(promptId),
          payload,
        );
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
    mutationFn: ({ index }) => {
      const payload = getRunTemplatePayload(index);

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

        if (!promptStreamUrl) {
          fallbackToHttpPolling({
            startRun: true,
            reason: "missing_prompt_stream_url",
          });
          return;
        }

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
      setResultsByIndex(index, (previous) => ({
        ...previous,
        isAnimating: false,
      }));
      enqueueSnackbar(error?.message || "Prompt run failed.", {
        variant: "error",
      });
    },
  });

  const { isPending: isAddingDraft, mutateAsync: addDraftToPromptAsync } =
    useMutation({
      mutationFn: async (data) => {
        const resolvedId = await ensurePromptDraft();
        return axios.post(
          endpoints.develop.runPrompt.addDraftInPrompt(resolvedId),
          data,
        );
      },
    });

  const debouncedSaveOrRunPromptTemplate = useDebouncedFunction(
    saveOrRunPromptTemplate,
    500,
    (args) => args[0].index,
  );

  const saveAndDraft = async (index) => {
    const currentVersion = selectedVersions[index];

    if (currentVersion.isDraft) {
      if (currentVersion.version) {
        debouncedSaveOrRunPromptTemplate({ index, isRun: false });
      } else {
        unsavedDrafts.current[index] = true;
      }
    } else {
      const payload = getSaveTemplatePayload(index, false);

      setSelectedVersionByIndex(index, (p) => {
        return {
          ...p,
          isDraft: true,
          version: null,
        };
      });

      unsavedDrafts.current[index] = true;

      await addDraftToPromptAsync(
        // @ts-ignore
        {
          new_prompts: [
            {
              variable_names: payload.variable_names,
              prompt_config: payload.prompt_config,
              evaluation_configs: [],
            },
          ],
        },
        {
          onSuccess: (newDraftRes) => {
            const newVersion = newDraftRes.data.result?.[0];

            setSelectedVersionByIndex(index, (p) => {
              return {
                ...p,
                version: newVersion?.template_version,
                lastSaved: newVersion?.updated_at,
                isDefault: newVersion?.is_default,
                isDraft: newVersion?.is_draft,
              };
            });

            // run the save which if remaining
            if (unsavedDrafts.current[index]) {
              debouncedSaveOrRunPromptTemplate({
                index,
                isRun: false,
              });
              unsavedDrafts.current[index] = null;
            }
          },
        },
      );
    }
  };

  const saveAndDraftAll = useCallback(
    async (saveDraftIndexes) => {
      const indexesToRun = saveDraftIndexes?.length
        ? saveDraftIndexes
        : selectedVersions.map((_, idx) => idx);

      const isDraftIndexes = indexesToRun.filter(
        (index) => selectedVersions[index]?.isDraft,
      );

      const isNotDraftIndexes = indexesToRun.filter(
        (index) => !selectedVersions[index]?.isDraft,
      );

      isDraftIndexes.forEach((index) => {
        debouncedSaveOrRunPromptTemplate({ index, isRun: false });
      });

      const payloads = isNotDraftIndexes.reduce((acc, index) => {
        acc[index] = getSaveTemplatePayload(index, false);
        return acc;
      }, {});

      setSelectedVersions((pre) => {
        return pre.map((version, idx) => {
          if (isNotDraftIndexes.includes(idx)) {
            return {
              ...version,
              isDraft: true,
              version: null,
            };
          }
          return version;
        });
      });

      isNotDraftIndexes.forEach((isNotDraftIndex) => {
        unsavedDrafts.current[isNotDraftIndex] = true;
      });

      if (isNotDraftIndexes.length) {
        // @ts-ignore
        const addResults = await addDraftToPromptAsync({
          new_prompts: isNotDraftIndexes.map(
            (isNotDraftIndex) => payloads[isNotDraftIndex],
          ),
        });

        const addDraftResults = addResults?.data.result;

        setSelectedVersions((pre) => {
          return pre.map((version, idx) => {
            const isNotDraftIndex = isNotDraftIndexes.findIndex(
              (id) => id === idx,
            );
            if (isNotDraftIndex !== -1) {
              const newVersion = addDraftResults[isNotDraftIndex];
              return {
                ...version,
                version: newVersion?.template_version,
                lastSaved: newVersion?.updated_at,
                isDefault: newVersion?.is_default,
                isDraft: newVersion?.is_draft,
              };
            }
            return version;
          });
        });

        isNotDraftIndexes.forEach((isNotDraftIndex) => {
          if (unsavedDrafts.current[isNotDraftIndex]) {
            debouncedSaveOrRunPromptTemplate({
              index: isNotDraftIndex,
              isRun: false,
            });

            unsavedDrafts.current[isNotDraftIndex] = null;
          }
        });
      }
    },
    [
      addDraftToPromptAsync,
      debouncedSaveOrRunPromptTemplate,
      getSaveTemplatePayload,
      selectedVersions,
      setSelectedVersions,
    ],
  );

  // Auto-save when user changes template format (skip initial load from API).
  const templateFormatUserChanged = useRef(false);
  useEffect(() => {
    if (!templateFormatUserChanged.current) return;
    saveAndDraftAll();
    templateFormatUserChanged.current = false;
  }, [templateFormat]); // eslint-disable-line react-hooks/exhaustive-deps

  const onRestoreVersion = (version) => {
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
            tokens: version?.metadata?.[index]?.usage?.total_tokens,
            responseTime: version?.metadata?.[index]?.response_time,
          },
          outputFormat:
            version?.prompt_config_snapshot?.configuration?.output_format,
        })),
        isAnimating: false,
        id: getRandomId(),
      },
    ]);
  };

  const addToCompare = async () => {
    if (selectedVersions.length === 3) {
      enqueueSnackbar("You can only compare 3 prompts at a time", {
        variant: "info",
      });
      return;
    }

    const newIndex = selectedVersions.length;

    setPromptsByIndex(newIndex, {
      prompts: DefaultMessages.map((content) => ({
        ...content,
        id: getRandomId(),
      })),
      id: getRandomId(),
    });

    setPlaceholdersByIndex(newIndex, []);

    setModelConfigByIndex(newIndex, {
      id: getRandomId(),
      ...modelConfigDefault,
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

    //@ts-ignore
    const newDraftRes = await addDraftToPromptAsync(
      //@ts-ignore
      {
        new_prompts: [
          {
            variable_names: {},
            prompt_config: [
              {
                messages: [...DefaultMessages],
                configuration: { ...modelConfigDefault },
              },
            ],
            evaluation_configs: [],
          },
        ],
      },
    );

    const newVersion = newDraftRes.data.result?.[0];

    setSelectedVersionByIndex(newIndex, (p) => {
      return {
        ...p,
        version: newVersion?.template_version,
        lastSaved: newVersion?.updated_at,
        isDefault: newVersion?.is_default,
        isDraft: newVersion?.is_draft,
        id: versionId,
      };
    });

    // run the save which if remaining
    if (unsavedDrafts.current[newIndex]) {
      debouncedSaveOrRunPromptTemplate({
        index: newIndex,
        isRun: false,
      });
      unsavedDrafts.current[newIndex] = null;
    }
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

    setSelectedVersions((e) => [e[0], ...newVersions]);
    setPrompts((e) => [e[0], ...newPrompts]);
    setPlaceholders((e) => [e[0], ...newPlaceholders]);
    setModelConfig((e) => [e[0], ...newModelConfigs]);
    setResults((e) => [e[0], ...newResults]);
    // Merge added versions' variables into the shared panel; base (index 0) wins on conflicts.
    setVariableData((prev) => ({ ...addedVariableData, ...prev }));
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
    unsavedDrafts.current[index] = null;
  };

  const saveAndRun = async (index) => {
    const promptId = await ensurePromptDraft();
    const targets =
      index === undefined ? selectedVersions.map((_, idx) => idx) : [index];
    if (index === undefined) {
      setLoadingStatus(selectedVersions.map(() => true));
    } else {
      setLoadingStatusByIndex(index, true);
    }

    // Runs carry only a version: the backend must have the latest saved model.
    const run = { stopped: false };
    const pending = pendingRunsRef.current;
    targets.forEach((target) => pending.set(target, run));
    let saveError = null;
    try {
      // Edits typed while a save is in flight queue another save of the same
      // draft; flush until none is left, so the run includes what the user sees.
      while (!run.stopped) {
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
    const owned = targets.filter((target) => pending.get(target) === run);
    owned.forEach((target) => pending.delete(target));
    if (!mountedRef.current || promptIdRef.current !== promptId) return;
    // The dispatch below uses the click-time column positions and versions.
    const current = selectedVersionsRef.current;
    const columnsMoved = current.length !== selectedVersions.length;
    const columnsChanged =
      columnsMoved ||
      targets.some((target) => {
        const before = selectedVersions[target]?.version;
        return before != null && current[target]?.version !== before;
      });
    const superseded = owned.length < targets.length;
    if (saveError || run.stopped || superseded || columnsChanged) {
      owned.forEach((target) => {
        const column = columnsMoved
          ? current.findIndex(
              (version) =>
                version?.version != null &&
                version.version === selectedVersions[target]?.version,
            )
          : target;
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
    if (columnsChanged) {
      enqueueSnackbar("The prompt changed while saving. Run it again.", {
        variant: "info",
      });
      return;
    }

    // If no index we run all
    if (index === undefined) {
      runningVersionIndexMapping.current = selectedVersions.reduce(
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
    (...v) => {
      setVariableData(...v);
      const saveDraftIndexes = prompts.reduce(
        (acc, { prompts: currentPrompts }, i) => {
          const finalVariables = getVariables(
            currentPrompts,
            v[0],
            templateFormat,
          );
          if (Object.keys(finalVariables).length) {
            acc.push(i);
          }
          return acc;
        },
        [],
      );

      saveAndDraftAll(saveDraftIndexes);
    },
    [saveAndDraftAll, setVariableData, prompts, templateFormat],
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
        getStreamingIds,
        setStreamingIdForVersion,
        pushStoppedIds,
        closeSocketByIndex,
        setModelConfig,
        ensurePromptDraft,
        isNewPromptDraft,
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
