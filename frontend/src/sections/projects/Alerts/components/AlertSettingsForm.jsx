import { Alert, Box, Button, Divider, Stack, Typography } from "@mui/material";
import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Controller, useForm } from "react-hook-form";
import FormTextFieldV2 from "src/components/FormTextField/FormTextFieldV2";
import {
  AlertConfigValidationSchema,
  criticalMustExceedWarning,
  getDefaultAlertConfigValues,
  getThresholdValueDefaults,
  isEmptyThreshold,
  previewThresholdValues,
} from "./validation";
import { zodResolver } from "@hookform/resolvers/zod";
import CardWrapper from "./CardWrapper";
import ThresholdPreview from "./ThresholdPreview";
import {
  alertTypes,
  directionOfAnomaly,
  intervalOptions,
  notificationOptions,
  thresholdOptions,
  timeOptions,
  alertDefinitionOptions,
  convertFiltersToPayload,
  evalUsesChoiceThreshold,
  feedbackThresholdHelp,
  isSpanAttrFilterValid,
  notificationPayload,
  otherDestinations,
  scoreSourceFilter,
  scoreSourceOptions,
  allowStoredNoEmails,
} from "../common";
import { FormSearchSelectFieldControl } from "src/components/FromSearchSelectField";
import AlertFilterBar from "./AlertFilterBar";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import RadioField from "src/components/RadioField/RadioField";
import { ShowComponent } from "src/components/show";
import ChipsInput from "../../../../components/ChipsInput/ChipsInput";
import { enqueueSnackbar } from "notistack";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import { LoadingButton } from "@mui/lab";
import {
  alertEventFields,
  applyAlertServerError,
  useCreateAlertMutation,
} from "../useCreateAlertMutation";
import PropTypes from "prop-types";
import { useDebounce } from "src/hooks/use-debounce";
import { useAlertStore } from "../store/useAlertStore";
import { useAlertSheetView } from "../store/useAlertSheetView";
import { useOrganization } from "src/contexts/OrganizationContext";
import { replayBlockProps } from "src/utils/replay-block";
import { isUUID } from "src/utils/utils";

const isValidEmail = (email) => /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email.trim());

export function matchPrefillEvaluation(evaluations, prefillMetric) {
  if (!Array.isArray(evaluations) || !prefillMetric) return null;
  const target = String(prefillMetric).trim();
  if (!target) return null;
  const byId = evaluations.find(
    (evaluation) => evaluation?.id && String(evaluation.id) === target,
  );
  if (byId) return byId;
  const lower = target.toLowerCase();
  return (
    evaluations.find((evaluation) => {
      const candidates = [
        evaluation?.name,
        evaluation?.eval_template_name,
        evaluation?.template_name,
      ];
      return candidates.some(
        (val) => typeof val === "string" && val.trim().toLowerCase() === lower,
      );
    }) || null
  );
}

// The metric types that watch one picked thing, whose id is the `metric`: an
// evaluation, or a feedback label.
const PICKED_METRIC_TYPES = ["evaluation_metrics", "annotation_score"];

// Whether the picked evaluation or feedback label is measured as the share of
// one of its choices, which the alert then names.
const usesChoice = (metricType, picked) =>
  metricType === "annotation_score"
    ? Boolean(picked?.choices?.length)
    : evalUsesChoiceThreshold(picked);

export function buildAlertPreviewPayload({
  name,
  observeId,
  metricType,
  thresholdOperator,
  thresholdType,
  criticalThresholdValue,
  warningThresholdValue,
  alertFrequency,
  filters,
  metric,
  thresholdMetricValue,
  selectedEval,
  scoreSource,
}) {
  const isFeedback = metricType === "annotation_score";
  const { observation_type, span_attributes_filters } =
    convertFiltersToPayload(filters);
  const payload = {
    name,
    project: observeId,
    metric_type: metricType,
    threshold_operator: thresholdOperator,
    threshold_type: thresholdType,
    ...(thresholdType !== "anomaly_detection" && {
      critical_threshold_value: criticalThresholdValue,
      warning_threshold_value: isEmptyThreshold(warningThresholdValue)
        ? null
        : warningThresholdValue,
    }),
    alert_frequency: alertFrequency,
    // Scores are not spans: only who gave them narrows a feedback alert.
    filters: isFeedback
      ? scoreSourceFilter(scoreSource)
      : {
          ...(observation_type.length > 0 && { observation_type }),
          ...(!isSpanAttrFilterValid(span_attributes_filters)
            ? {}
            : { span_attributes_filters }),
        },
  };

  if (metricType === "evaluation_metrics" || isFeedback) {
    payload.metric = metric;
    if (thresholdMetricValue && usesChoice(metricType, selectedEval)) {
      payload.threshold_metric_value = thresholdMetricValue;
    }
  }

  return payload;
}

export default function AlertSettingsForm({
  onThresholdTypeChange,
  setThresholdOperator,
  setWarningValue,
  setCriticalValue,
  setFormIsDirty,
  onPayloadChange,
}) {
  const {
    selectedProject,
    alertType,
    prefillMetric,
    setPrefillMetric,
    prefillName,
    prefillFilters,
    prefillNotices,
    handleChangeAlertType,
    handleCloseCreateAlert,
    openSheetView,
    duplicateAlertName,
    refreshGrid,
    handleCloseSheetView,
    setHasData,
    setConfirmationModalOpen,
  } = useAlertStore();

  const { alertRuleDetails, refreshGrid: refreshIssues } = useAlertSheetView();
  const { currentOrganizationId } = useOrganization();
  const queryClient = useQueryClient();
  const matchingAlertDetails =
    openSheetView &&
    alertRuleDetails?.id != null &&
    String(alertRuleDetails.id) === String(openSheetView)
      ? alertRuleDetails
      : null;
  const observeId = selectedProject || matchingAlertDetails?.project || null;

  const buildFormValues = useCallback(
    () =>
      allowStoredNoEmails(
        getDefaultAlertConfigValues({
          ...(openSheetView && matchingAlertDetails),
          name: openSheetView
            ? duplicateAlertName || matchingAlertDetails?.name || ""
            : prefillName || "",
          ...(alertType &&
            !openSheetView && {
              metricType: alertType,
            }),
          ...(prefillFilters &&
            !openSheetView && {
              filters: prefillFilters,
            }),
        }),
        Boolean(openSheetView && !duplicateAlertName),
      ),
    [
      openSheetView,
      matchingAlertDetails,
      duplicateAlertName,
      alertType,
      prefillName,
      prefillFilters,
    ],
  );

  const {
    control,
    watch,
    handleSubmit,
    setValue,
    reset,
    setError,
    trigger,
    formState: { errors, isDirty, defaultValues },
  } = useForm({
    defaultValues: buildFormValues(),
    resolver: zodResolver(AlertConfigValidationSchema),
    mode: "onChange",
    reValidateMode: "onChange",
  });

  // defaultValues is mount-only, so an alert that arrives later has to be pushed in.
  const hydratedKeyRef = useRef(null);

  useEffect(() => {
    if (!openSheetView) {
      hydratedKeyRef.current = null;
      return;
    }
    if (!matchingAlertDetails?.id) return;
    const key = `${matchingAlertDetails.id}|${duplicateAlertName ?? ""}`;
    if (hydratedKeyRef.current === key) return;
    hydratedKeyRef.current = key;
    reset(buildFormValues());
  }, [
    openSheetView,
    matchingAlertDetails,
    duplicateAlertName,
    buildFormValues,
    reset,
  ]);

  const metricType = watch("metric_type");
  const metric = watch("metric");

  const selectedNotificationMethod = watch("notification.method");
  // What an edit of the shown channel leaves as it is (notificationPayload).
  const keptDestinations =
    openSheetView &&
    !duplicateAlertName &&
    selectedNotificationMethod === defaultValues?.notification?.method
      ? otherDestinations(matchingAlertDetails, selectedNotificationMethod)
      : "";
  const thresholdType = watch("threshold_type");

  useEffect(() => {
    if (openSheetView) {
      setFormIsDirty(isDirty);
    }
  }, [isDirty, openSheetView, setFormIsDirty]);

  const debouncedName = useDebounce(watch("name"), 300);
  const debouncedWarning = useDebounce(watch("warning_threshold_value"), 300);
  const debouncedCritical = useDebounce(watch("critical_threshold_value"), 300);
  const debouncedOperator = useDebounce(watch("threshold_operator"), 300);
  const debouncedType = useDebounce(watch("threshold_type"), 300);
  const debouncedMetricType = useDebounce(watch("metric_type"), 300);
  const debouncedFrequency = useDebounce(watch("alert_frequency"), 300);
  const debouncedMetric = useDebounce(watch("metric"), 300);
  const debouncedThresHoldMetricValue = useDebounce(
    watch("threshold_metric_value"),
    300,
  );

  const debounceWatchedFilters = useDebounce(watch("filters"), 300);
  const scoreSource = watch("score_source");
  const pagerdutyConfigured = watch("notification.pagerduty.configured");
  const dynatraceConfigured = watch("notification.dynatrace.configured");

  const { data: expandedEvaluations } = useQuery({
    queryKey: ["observe-evaluations", observeId],
    queryFn: () =>
      axios.get(endpoints.project.getTraceEvals(), {
        params: {
          project_id: observeId,
        },
      }),
    select: (res) => res?.data?.result,
    enabled: Boolean(observeId && metricType === "evaluation_metrics"),
  });

  const { data: prefillEvaluations } = useQuery({
    queryKey: ["observe-evaluations", observeId, "ref", prefillMetric],
    queryFn: () =>
      axios.get(endpoints.project.getTraceEvals(), {
        params: {
          project_id: observeId,
          eval_ref: prefillMetric,
        },
      }),
    select: (res) => res?.data?.result,
    enabled: Boolean(
      observeId &&
        metricType === "evaluation_metrics" &&
        !openSheetView &&
        isUUID(prefillMetric),
    ),
  });

  useEffect(() => {
    if (
      openSheetView ||
      metricType !== "evaluation_metrics" ||
      !prefillMetric ||
      metric ||
      !Array.isArray(prefillEvaluations) ||
      prefillEvaluations.length !== 1
    ) {
      return;
    }
    const [matched] = prefillEvaluations;
    if (matched?.id) {
      setValue("metric", matched.id, { shouldValidate: true });
      setPrefillMetric?.("");
    }
  }, [
    openSheetView,
    metricType,
    prefillMetric,
    setPrefillMetric,
    metric,
    prefillEvaluations,
    setValue,
  ]);

  // The labels the server lets an alert of this project watch.
  const isFeedback = metricType === "annotation_score";
  const { data: feedbackLabels, isSuccess: feedbackLabelsLoaded } = useQuery({
    queryKey: ["feedback-alert-labels", observeId],
    queryFn: () =>
      axios.get(endpoints.project.getMonitorMetricOptions, {
        params: { project_id: observeId },
      }),
    select: (res) =>
      res?.data?.result?.filter(
        (option) => option?.metric_type === "annotation_score",
      ),
    enabled: Boolean(observeId && isFeedback),
  });
  const pickable = isFeedback ? feedbackLabels : expandedEvaluations;

  // The picked evaluation or, for a feedback score alert, the picked label.
  const selectedEval = useMemo(
    () => pickable?.find((option) => option?.id === metric),
    [pickable, metric],
  );
  const selectedEvalOutputType = selectedEval?.output_type ?? null;
  // The eval the preview payload actually names. The payload carries the
  // debounced metric, so for 300ms after a switch it still points at the old
  // eval; gating on the live one in that window previews a choice eval with no
  // label, and the backend rejects it.
  const debouncedSelectedEval = useMemo(
    () => pickable?.find((option) => option?.id === debouncedMetric),
    [pickable, debouncedMetric],
  );
  // Choice and Pass/Fail evals aggregate to a rate between 0 and 1; score
  // evals are avg(output_float) with no upper bound, so only the bounded
  // kinds get the fraction label. percentage_change divides this same field
  // by 100 for every metric type (backend: 0-100 scale), so that mode is
  // labelled as a percent instead.
  const isEvalFractionScale =
    metricType === "evaluation_metrics" &&
    thresholdType === "static" &&
    ["choices", "Pass/Fail"].includes(selectedEvalOutputType);
  const isPercentScale = thresholdType === "percentage_change";

  const feedbackHelp = feedbackThresholdHelp({
    metricType,
    thresholdType,
    labelType: selectedEvalOutputType,
  });

  const selectedMetricOptions = useMemo(() => {
    if (pickable?.length > 0 && metric) {
      if (!usesChoice(metricType, selectedEval)) return [];
      return (
        selectedEval?.choices?.map((choice) => ({
          label: choice,
          value: choice,
        })) ?? []
      );
    }
    return [];
  }, [pickable, metric, metricType, selectedEval]);
  const showChoice =
    PICKED_METRIC_TYPES.includes(metricType) &&
    Boolean(metric) &&
    selectedMetricOptions.length > 0;

  const queryPayload = useMemo(
    () =>
      buildAlertPreviewPayload({
        name: debouncedName,
        observeId,
        metricType: debouncedMetricType,
        thresholdOperator: debouncedOperator,
        thresholdType: debouncedType,
        criticalThresholdValue: debouncedCritical,
        warningThresholdValue: debouncedWarning,
        alertFrequency: debouncedFrequency,
        filters: debounceWatchedFilters,
        metric: debouncedMetric,
        thresholdMetricValue: debouncedThresHoldMetricValue,
        selectedEval: debouncedSelectedEval,
        scoreSource,
      }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [
    observeId,
    debouncedMetricType,
    debouncedOperator,
    debouncedType,
    debouncedCritical,
    debouncedWarning,
    debouncedFrequency,
    debouncedMetric,
    debouncedThresHoldMetricValue,
    debouncedSelectedEval,
    scoreSource,
    // eslint-disable-next-line react-hooks/exhaustive-deps
    JSON.stringify(debounceWatchedFilters),
  ]);

  // Validation logic
  const isQueryEnabled = useMemo(() => {
    // An anomaly alert has no levels: its range comes from the history.
    const hasLevels = debouncedType !== "anomaly_detection";
    const relevantFields = [
      "metric_type",
      "threshold_operator",
      "threshold_type",
      ...(hasLevels
        ? ["critical_threshold_value", "warning_threshold_value"]
        : []),
      "alert_frequency",
    ];
    const hasErrors = relevantFields.some((field) => errors[field]);

    const requiredFieldsValid =
      observeId &&
      debouncedMetricType &&
      debouncedOperator &&
      debouncedType &&
      // Presence, not truthiness — 0 is a valid threshold and would
      // otherwise disable the preview graph for the whole form.
      (!hasLevels || debouncedCritical !== undefined) &&
      debouncedFrequency &&
      !hasErrors &&
      (PICKED_METRIC_TYPES.includes(debouncedMetricType)
        ? debouncedMetric &&
          // Wait for the debounced metric to catch up with the picker, so the
          // preview never runs for the eval the user just left.
          debouncedMetric === metric &&
          // Until the eval list resolves, a Pass/Fail eval looks like a score
          // one and would be previewed without the label it needs.
          debouncedSelectedEval &&
          // A choice-thresholded eval's graph requires the chosen label; firing
          // the preview before it is set 400s. Score evals need no choice.
          (!usesChoice(debouncedMetricType, debouncedSelectedEval) ||
            debouncedThresHoldMetricValue)
        : true);

    const isThresholdValid = (() => {
      // Anomaly alerts have no configured levels. Warning is optional.
      if (!hasLevels || isEmptyThreshold(debouncedWarning)) {
        return true;
      }
      if (
        debouncedOperator === "less_than" ||
        debouncedOperator === "greater_than"
      ) {
        return criticalMustExceedWarning(debouncedOperator, debouncedType)
          ? debouncedCritical > debouncedWarning
          : debouncedCritical < debouncedWarning;
      }
      return true;
    })();

    return (
      requiredFieldsValid && isThresholdValid && (!openSheetView || isDirty)
    );
  }, [
    observeId,
    debouncedMetricType,
    debouncedOperator,
    debouncedType,
    debouncedCritical,
    debouncedWarning,
    debouncedFrequency,
    debouncedMetric,
    metric,
    debouncedThresHoldMetricValue,
    debouncedSelectedEval,
    errors,
    openSheetView,
    isDirty,
  ]);

  // A choice-thresholded eval with no label yet has nothing to preview; the
  // chart says so rather than keep drawing the eval the user just left.
  const previewAwaitingLabel = Boolean(
    PICKED_METRIC_TYPES.includes(debouncedMetricType) &&
      debouncedMetric === metric &&
      (debouncedMetricType === "annotation_score" && !debouncedMetric
        ? true
        : usesChoice(debouncedMetricType, debouncedSelectedEval) &&
          !debouncedThresHoldMetricValue),
  );

  useEffect(() => {
    onPayloadChange(queryPayload, isQueryEnabled, previewAwaitingLabel);
  }, [queryPayload, isQueryEnabled, previewAwaitingLabel, onPayloadChange]);

  useEffect(() => {
    if (queryPayload) {
      setThresholdOperator(queryPayload?.threshold_operator);
      setWarningValue(queryPayload?.warning_threshold_value);
      setCriticalValue(queryPayload?.critical_threshold_value);
    }
  }, [queryPayload, setThresholdOperator, setWarningValue, setCriticalValue]);

  const [submitError, setSubmitError] = useState(null);

  const { mutate: createAlert, isPending: isCreating } = useCreateAlertMutation(
    {
      metricType,
      notificationMethod: selectedNotificationMethod,
      // The server makes a copy, so that a destination this form only holds
      // masked, or not at all, comes from the original alert.
      reset: () => reset(getDefaultAlertConfigValues()),
      handleClose: handleCloseCreateAlert,
      duplicateId: duplicateAlertName ? alertRuleDetails?.id : undefined,
      onSuccessCallback: () => {
        setSubmitError(null);
        trackEvent(Events.alertHomepageLoaded, {
          [PropertyName.source]: "redirection_after_alert_confirmation",
        });
        refreshGrid();
        setHasData(true);
        if (duplicateAlertName) {
          handleCloseSheetView();
        }
      },
      onErrorCallback: (error) => {
        applyAlertServerError(error, {
          setError,
          setServerError: setSubmitError,
        });
      },
    },
  );

  const { mutate: updateAlert, isPending: isUpdating } = useMutation({
    mutationFn: (data) => {
      return axios.patch(
        `${endpoints.project.createMonitor}${openSheetView}/`,
        data,
      );
    },
    onSuccess: (data, variables) => {
      setSubmitError(null);
      enqueueSnackbar("Alert updated successfully", {
        variant: "success",
      });
      trackEvent(Events.createAlertConfirmed, {
        [PropertyName.formFields]: alertEventFields(
          variables,
          metricType,
          selectedNotificationMethod,
        ),
      });
      handleCloseCreateAlert();
      refreshGrid();
      refreshIssues();
      // The details-page graph is keyed only on the alert id + date window, so
      // a threshold_type or config change leaves its cache stale until the 10s
      // poll happens to refetch. Invalidate it so the saved graph updates now.
      queryClient.invalidateQueries({ queryKey: ["alert-graph"] });
    },
    onError: (error) => {
      applyAlertServerError(error, {
        setError,
        setServerError: setSubmitError,
      });
    },
  });

  const isUpdate = Boolean(openSheetView && !duplicateAlertName);

  const buildMonitorPayload = (data) => {
    const { observation_type, span_attributes_filters } =
      convertFiltersToPayload(data?.filters);
    const notificationFields = notificationPayload(
      data?.notification,
      defaultValues?.notification,
      isUpdate,
    );
    // Send the choice only for an eval known to take one. While the eval list
    // is unresolved an update leaves it out: the server keeps the stored choice
    // for a Pass/Fail eval and drops it for a score eval, where resending it
    // would 400 with no visible field to clear. A new alert has no stored
    // choice to fall back on, so it keeps sending what the form holds.
    const sendChoice = selectedEval
      ? usesChoice(data?.metric_type, selectedEval)
      : !isUpdate;
    // Warning is optional. An update leaves it out while it is still as empty
    // as when the form loaded, so a stored level the form cannot show as a
    // number is kept; a cleared Warning is sent as null.
    const warningEmpty = isEmptyThreshold(data?.warning_threshold_value);
    const keepStoredWarning =
      isUpdate &&
      warningEmpty &&
      isEmptyThreshold(defaultValues?.warning_threshold_value);

    return {
      name: data?.name,
      metric_type: data?.metric_type,
      project: observeId,
      ...(currentOrganizationId && { organization: currentOrganizationId }),
      alert_frequency: data?.alert_frequency,
      filters:
        data?.metric_type === "annotation_score"
          ? scoreSourceFilter(data?.score_source)
          : {
              ...(observation_type.length > 0 && { observation_type }),
              ...(span_attributes_filters.length > 0 && {
                span_attributes_filters,
              }),
            },
      threshold_type: data?.threshold_type,
      threshold_operator: data?.threshold_operator,
      ...(data?.threshold_type !== "anomaly_detection" && {
        critical_threshold_value: data?.critical_threshold_value,
        ...(!keepStoredWarning && {
          warning_threshold_value: warningEmpty
            ? null
            : data?.warning_threshold_value,
        }),
      }),
      ...(PICKED_METRIC_TYPES.includes(data?.metric_type) && {
        metric: data?.metric,
        ...(data?.threshold_metric_value &&
          sendChoice && {
            threshold_metric_value: data?.threshold_metric_value,
          }),
      }),
      ...notificationFields,
      ...(data?.threshold_type === "percentage_change" && {
        auto_threshold_time_window: data?.auto_threshold_time_window,
      }),
    };
  };

  const handleCreateAlert = (data) => {
    setSubmitError(null);

    if (
      selectedMetricOptions?.length > 0 &&
      PICKED_METRIC_TYPES.includes(data?.metric_type) &&
      !data?.threshold_metric_value
    ) {
      setError("threshold_metric_value", {
        message: "Choice is required",
      });
      return;
    }

    const payload = buildMonitorPayload(data);

    if (openSheetView && !duplicateAlertName) {
      updateAlert(payload);
    } else {
      createAlert(payload);
    }
  };

  const handleThresholdSwapIfNeeded = useCallback(
    (operatorInput, thresholdTypeInput) => {
      const warningValue = parseFloat(watch("warning_threshold_value"));
      const criticalValue = parseFloat(watch("critical_threshold_value"));

      if (
        !isNaN(warningValue) &&
        !isNaN(criticalValue) &&
        (operatorInput === "less_than" || operatorInput === "greater_than")
      ) {
        const shouldSwap = criticalMustExceedWarning(
          operatorInput,
          thresholdTypeInput,
        )
          ? criticalValue <= warningValue
          : criticalValue >= warningValue;

        if (shouldSwap) {
          setValue("warning_threshold_value", criticalValue);
          setValue("critical_threshold_value", warningValue);
          setWarningValue(criticalValue);
          setCriticalValue(warningValue);
        }
      }
    },
    [watch, setValue, setWarningValue, setCriticalValue],
  );

  return (
    <Box
      sx={{
        minHeight: "600px",
      }}
    >
      <Stack>
        <Typography
          color={"text.primary"}
          variant="s1"
          fontWeight={"fontWeightSemiBold"}
        >
          Manage alert settings
        </Typography>
        <Typography
          color={"text.primary"}
          variant="s1"
          fontWeight={"fontWeightRegular"}
        >
          Create alert to get notification
        </Typography>
      </Stack>
      {!openSheetView && prefillNotices?.length > 0 && (
        <Alert
          severity="info"
          data-testid="alert-prefill-notice"
          sx={{ mt: 2 }}
        >
          <Typography variant="caption" fontWeight="fontWeightSemiBold">
            Some chart settings could not be carried over — review before
            saving:
          </Typography>
          <Box component="ul" sx={{ m: 0, pl: 2, mt: 0.5 }}>
            {prefillNotices.map((notice) => (
              <li key={notice}>
                <Typography variant="caption">{notice}</Typography>
              </li>
            ))}
          </Box>
        </Alert>
      )}
      <form noValidate onSubmit={handleSubmit(handleCreateAlert)}>
        <Box
          sx={{
            mt: 3,
            display: "flex",
            flexDirection: "column",
            gap: 3,
          }}
        >
          <FormTextFieldV2
            control={control}
            required
            placeholder="Enter alert name"
            fieldName="name"
            label="Name"
            size="small"
            fullWidth
            inputProps={{ "data-alert-field": "name" }}
          />
          <CardWrapper order={0} title="Define Metrics & Interval">
            <Box
              sx={{
                padding: 3,
                display: "flex",
                flexDirection: "row",
                gap: 2,
                alignItems: "center",
              }}
            >
              <FormSearchSelectFieldControl
                control={control}
                fieldName={"metric_type"}
                label="Metric"
                size="small"
                fullWidth
                inputProps={{ "data-alert-field": "metric-type" }}
                onChange={(e) => {
                  handleChangeAlertType(e?.target?.value);
                  // FormSearchSelectFieldControl calls this onChange BEFORE
                  // react-hook-form's own field.onChange, so metric_type in
                  // form state is still the old value at this point. Set it
                  // here so the zod re-validation below (and the scale
                  // lookup) both see the metric the user just picked, not
                  // the one they're leaving.
                  setValue("metric_type", e?.target?.value);
                  // An evaluation is no feedback label, nor the other way
                  // round: what was picked for the one is not kept.
                  if (
                    e?.target?.value !== metricType &&
                    (isFeedback || e?.target?.value === "annotation_score")
                  ) {
                    setValue("metric", "");
                    setValue("threshold_metric_value", "");
                  }
                  // Reset the thresholds only when the switch actually moves
                  // them onto a different scale. Overwriting unconditionally
                  // would destroy a saved value (e.g. a stored 250) on a
                  // switch between two metrics that read the field the same
                  // way.
                  const previous = getThresholdValueDefaults(
                    metricType,
                    thresholdType,
                  );
                  const next = getThresholdValueDefaults(
                    e?.target?.value,
                    thresholdType,
                  );
                  if (previous.critical !== next.critical) {
                    // Set both before validating — the cross-field
                    // (critical > warning) check in the zod schema needs both
                    // new values in place together, or validating right after
                    // the first setValue checks it against the other field's
                    // stale value and raises a spurious error.
                    setValue("critical_threshold_value", next.critical);
                    // An empty Warning stays empty: it is optional.
                    if (!isEmptyThreshold(watch("warning_threshold_value"))) {
                      setValue("warning_threshold_value", next.warning);
                    }
                  }
                  trigger([
                    "metric",
                    "critical_threshold_value",
                    "warning_threshold_value",
                  ]);
                }}
                options={alertTypes.flatMap((group, groupIndex) => [
                  {
                    label: group.category,
                    value: `__group_${group.category}`,
                    isGroup: true,
                  },
                  ...group.options.map((opt) => ({
                    label: opt.label,
                    value: opt.value,
                  })),
                  {
                    isDivider: true,
                    component:
                      groupIndex !== alertTypes.length - 1 ? (
                        <Divider sx={{ my: 0.5 }} />
                      ) : null,
                  },
                ])}
              />
              <ShowComponent condition={metricType === "evaluation_metrics"}>
                <Typography>of</Typography>
                <FormSearchSelectFieldControl
                  control={control}
                  fieldName={"metric"}
                  label="Metric"
                  required
                  size="small"
                  options={expandedEvaluations?.map((evaluation) => ({
                    label: evaluation?.name,
                    value: evaluation?.id,
                  }))}
                  fullWidth
                  onChange={() => {
                    setValue("threshold_metric_value", "");
                  }}
                  // sx={{
                  //   flex: 1,
                  //   maxWidth: { sm: "300px", md: "400px", lg: "600px" },
                  //   minWidth: { sm: "400px" },
                  // }}
                />
              </ShowComponent>
              <ShowComponent condition={isFeedback}>
                <Typography>on</Typography>
                <FormSearchSelectFieldControl
                  control={control}
                  fieldName={"metric"}
                  label="Label"
                  required
                  size="small"
                  options={feedbackLabels?.map((label) => ({
                    label: label?.name,
                    value: label?.id,
                  }))}
                  fullWidth
                  inputProps={{ "data-alert-field": "feedback-label" }}
                  onChange={() => {
                    setValue("threshold_metric_value", "");
                  }}
                />
              </ShowComponent>
              <FormSearchSelectFieldControl
                control={control}
                fieldName={"alert_frequency"}
                label="Interval"
                size="small"
                options={intervalOptions}
                fullWidth
                inputProps={{ "data-alert-field": "interval" }}
                // sx={{
                //   flex: 1,
                //   maxWidth: { sm: "300px", md: "400px", lg: "600px" },
                //   minWidth: { sm: "400px" },
                // }}
              />
            </Box>
            {isFeedback &&
              feedbackLabelsLoaded &&
              !(feedbackLabels?.length > 0) && (
                <Alert
                  severity="info"
                  sx={{ mx: 3, mb: 3 }}
                  data-testid="no-feedback-labels"
                >
                  This project has no thumbs, star, number or category label
                  yet. Add one on a trace under Annotations, then choose it
                  here.
                </Alert>
              )}
          </CardWrapper>
          <CardWrapper
            order={1}
            title={isFeedback ? "Filter Scores" : "Filter Events"}
          >
            <Box
              sx={{
                padding: 3,
                display: "flex",
                flexDirection: "column",
                gap: 2,
              }}
            >
              {isFeedback ? (
                <FormSearchSelectFieldControl
                  control={control}
                  fieldName={"score_source"}
                  label="Source"
                  size="small"
                  options={scoreSourceOptions}
                  showClear={false}
                  inputProps={{ "data-alert-field": "score-source" }}
                  sx={{ maxWidth: "400px" }}
                />
              ) : (
                <AlertFilterBar
                  control={control}
                  setValue={setValue}
                  projectId={observeId}
                />
              )}
            </Box>
          </CardWrapper>
          <CardWrapper order={2} title="Define Alert">
            <Stack gap={3}>
              <Box
                sx={{
                  padding: 1.75,
                }}
              >
                <RadioField
                  label={""}
                  control={control}
                  fieldName={"threshold_type"}
                  options={alertDefinitionOptions}
                  optionColor="text.primary"
                  onChange={(e) => {
                    onThresholdTypeChange(e?.target?.value);
                    // Same scale-guarded re-derivation as the metric-type
                    // switch above — static and percentage_change read this
                    // field on different scales (fraction vs percent) for
                    // eval metrics, but a switch that keeps the same scale
                    // must leave a saved value alone.
                    const previous = getThresholdValueDefaults(
                      metricType,
                      thresholdType,
                    );
                    const next = getThresholdValueDefaults(
                      metricType,
                      e?.target?.value,
                    );
                    if (previous.critical !== next.critical) {
                      // Set both before validating — see the same note on the
                      // metric_type handler above.
                      setValue("critical_threshold_value", next.critical);
                      if (!isEmptyThreshold(watch("warning_threshold_value"))) {
                        setValue("warning_threshold_value", next.warning);
                      }
                    }
                    handleThresholdSwapIfNeeded(
                      watch("threshold_operator"),
                      e?.target?.value,
                    );
                    if (
                      debouncedWarning !== undefined ||
                      debouncedCritical !== undefined ||
                      debouncedOperator ||
                      e?.target?.value
                    ) {
                      trigger([
                        "critical_threshold_value",
                        "warning_threshold_value",
                      ]);
                    }
                  }}
                />
              </Box>

              <Divider flexItem />
              <ShowComponent condition={thresholdType === "percentage_change"}>
                <Stack direction={"row"} gap={2} px={3}>
                  <Typography>
                    Compare percentage change higher or lower to{" "}
                  </Typography>
                  <FormSearchSelectFieldControl
                    required
                    control={control}
                    fieldName={"auto_threshold_time_window"}
                    label="Time"
                    size="small"
                    options={timeOptions}
                    sx={{
                      flex: 1,
                      maxWidth: "400px",
                    }}
                  />
                </Stack>
              </ShowComponent>
              <ShowComponent
                condition={["static", "percentage_change"].includes(
                  thresholdType,
                )}
              >
                <Stack
                  sx={{
                    px: 3,
                    pb: 3,
                    gap: 3,
                  }}
                >
                  <CardWrapper
                    icon={"/assets/icons/ic_critical.svg"}
                    title="Critical"
                    iconColor={"status.danger.fg"}
                    bgColor="status.danger.bg"
                  >
                    <Box
                      sx={{
                        padding: 3,
                        display: "flex",
                        alignItems: "flex-start",
                        gap: 2,
                      }}
                    >
                      <ShowComponent condition={showChoice}>
                        <Stack
                          sx={{
                            flexDirection: "row",
                            gap: 2,
                            alignItems: "center",
                          }}
                        >
                          <FormSearchSelectFieldControl
                            control={control}
                            fieldName={"threshold_metric_value"}
                            label="Choice"
                            size="small"
                            options={selectedMetricOptions}
                            sx={{
                              flex: 1,
                              maxWidth: "400px",
                            }}
                          />
                          <Typography
                            variant="s1"
                            color={"text.primary"}
                            fontWeight={"fontWeightRegular"}
                          >
                            of
                          </Typography>
                        </Stack>
                      </ShowComponent>
                      <FormSearchSelectFieldControl
                        control={control}
                        fieldName={"threshold_operator"}
                        onChange={(e) => {
                          handleThresholdSwapIfNeeded(
                            e?.target?.value,
                            watch("threshold_type"),
                          );
                          if (
                            debouncedWarning !== undefined ||
                            debouncedCritical !== undefined ||
                            e?.target?.value ||
                            debouncedType
                          ) {
                            trigger([
                              "critical_threshold_value",
                              "warning_threshold_value",
                            ]);
                          }
                        }}
                        label="Threshold"
                        size="small"
                        options={thresholdOptions}
                        inputProps={{
                          "data-alert-field": "critical-threshold-operator",
                        }}
                        sx={{
                          flex: 1,
                          maxWidth: "400px",
                        }}
                      />
                      <FormTextFieldV2
                        control={control}
                        fieldName="critical_threshold_value"
                        onChange={(e) => {
                          if (
                            debouncedWarning !== undefined ||
                            e?.target?.value !== undefined ||
                            debouncedOperator ||
                            debouncedType
                          ) {
                            trigger([
                              "critical_threshold_value",
                              "warning_threshold_value",
                            ]);
                          }
                        }}
                        label={
                          isEvalFractionScale
                            ? "Value (0-1)"
                            : isPercentScale
                              ? "Percentage"
                              : "Value"
                        }
                        helperText={
                          isEvalFractionScale
                            ? "Fraction between 0 and 1, e.g. 0.095 for 9.5%"
                            : feedbackHelp
                        }
                        size="small"
                        fullWidth
                        fieldType="number"
                        inputProps={{
                          "data-alert-field": "critical-threshold-value",
                        }}
                        sx={{
                          maxWidth: "400px",
                        }}
                      />
                    </Box>
                  </CardWrapper>
                  <CardWrapper
                    icon={"/assets/icons/ic_warning.svg"}
                    title="Warning"
                    iconColor="status.warning.fg"
                    bgColor="status.warning.bg"
                  >
                    <Box
                      sx={{
                        padding: 3,
                        display: "flex",
                        alignItems: "flex-start",
                        gap: 2,
                      }}
                    >
                      <ShowComponent condition={showChoice}>
                        <Stack
                          sx={{
                            flexDirection: "row",
                            gap: 2,
                            alignItems: "center",
                          }}
                        >
                          <FormSearchSelectFieldControl
                            control={control}
                            fieldName={"threshold_metric_value"}
                            label="Choice"
                            size="small"
                            options={selectedMetricOptions}
                            sx={{
                              flex: 1,
                              maxWidth: "400px",
                            }}
                          />
                          <Typography
                            variant="s1"
                            color={"text.primary"}
                            fontWeight={"fontWeightRegular"}
                          >
                            of
                          </Typography>
                        </Stack>
                      </ShowComponent>
                      <FormSearchSelectFieldControl
                        control={control}
                        fieldName={"threshold_operator"}
                        onChange={(e) => {
                          handleThresholdSwapIfNeeded(
                            e?.target?.value,
                            watch("threshold_type"),
                          );
                          if (
                            debouncedWarning !== undefined ||
                            debouncedCritical !== undefined ||
                            e?.target?.value ||
                            debouncedType
                          ) {
                            trigger([
                              "critical_threshold_value",
                              "warning_threshold_value",
                            ]);
                          }
                        }}
                        label="Threshold"
                        size="small"
                        options={thresholdOptions}
                        showClear={false}
                        inputProps={{
                          "data-alert-field": "warning-threshold-operator",
                        }}
                        sx={{
                          flex: 1,
                          maxWidth: "400px",
                        }}
                      />
                      <FormTextFieldV2
                        control={control}
                        fieldName="warning_threshold_value"
                        onChange={(e) => {
                          if (
                            e?.target?.value !== undefined ||
                            debouncedCritical !== undefined ||
                            debouncedOperator ||
                            debouncedType
                          ) {
                            trigger([
                              "critical_threshold_value",
                              "warning_threshold_value",
                            ]);
                          }
                        }}
                        label={
                          isEvalFractionScale
                            ? "Value (0-1)"
                            : isPercentScale
                              ? "Percentage"
                              : "Value"
                        }
                        helperText={
                          isEvalFractionScale
                            ? "Fraction between 0 and 1, e.g. 0.095 for 9.5%"
                            : feedbackHelp
                        }
                        size="small"
                        fullWidth
                        fieldType="number"
                        inputProps={{
                          "data-alert-field": "warning-threshold-value",
                        }}
                        sx={{
                          maxWidth: "400px",
                        }}
                      />
                    </Box>
                  </CardWrapper>
                </Stack>
              </ShowComponent>
              <ShowComponent condition={thresholdType === "anomaly_detection"}>
                <Stack
                  gap={3}
                  flexDirection={"column"}
                  sx={{
                    p: 3,
                    pt: 0,
                  }}
                >
                  {/* <CardWrapper hideOrder title="Level of responsiveness">
                    <Stack
                      direction={"column"}
                      gap={2}
                      sx={{
                        p: 3,
                      }}
                    >
                      <Typography
                        variant="s1"
                        color={"text.primary"}
                        fontWeight={"fontWeightRegular"}
                      >
                        Choose your level of anomaly responsiveness. Higher
                        thresholds means alerts for most anomalies. Lower
                        thresholds means alerts only for larger ones.
                      </Typography>
                      <FormSearchSelectFieldControl
                        control={control}
                        fieldName={"anomalyLevelThreshold"}
                        label="Threshold"
                        size="small"
                        options={levelOfResponsiveness}
                        fullWidth
                        sx={{
                          flex: 1,
                          maxWidth: { sm: "300px", md: "400px", lg: "600px" },
                          minWidth: { sm: "400px" },
                        }}
                      />
                    </Stack>
                  </CardWrapper> */}
                  <CardWrapper hideOrder title="Direction of anomaly movement ">
                    <Stack
                      direction={"column"}
                      gap={2}
                      sx={{
                        p: 3,
                      }}
                    >
                      <Typography
                        variant="s1"
                        color={"text.primary"}
                        fontWeight={"fontWeightRegular"}
                      >
                        Choose the side to watch. The usual range is learned
                        from the metric&apos;s last periods; at least 3 with
                        data are needed. The first check only learns, and you
                        get one alert each time the metric leaves the range.
                      </Typography>
                      <Stack
                        sx={{
                          flexDirection: "row",
                          gap: 2,
                          alignItems: "center",
                        }}
                      >
                        <ShowComponent condition={showChoice}>
                          <Stack
                            sx={{
                              flexDirection: "row",
                              gap: 2,
                              alignItems: "center",
                            }}
                          >
                            <FormSearchSelectFieldControl
                              control={control}
                              fieldName={"threshold_metric_value"}
                              label="Choice"
                              size="small"
                              options={selectedMetricOptions}
                              sx={{
                                flex: 1,
                                maxWidth: "400px",
                              }}
                            />
                            <Typography
                              variant="s1"
                              color={"text.primary"}
                              fontWeight={"fontWeightRegular"}
                            >
                              of
                            </Typography>
                          </Stack>
                        </ShowComponent>
                        <FormSearchSelectFieldControl
                          control={control}
                          fieldName={"threshold_operator"}
                          label="Threshold"
                          size="small"
                          options={directionOfAnomaly}
                          fullWidth
                          sx={{
                            flex: 1,
                            maxWidth: { sm: "300px", md: "400px", lg: "600px" },
                            minWidth: { sm: "400px" },
                          }}
                        />
                      </Stack>
                    </Stack>
                  </CardWrapper>
                </Stack>
              </ShowComponent>
            </Stack>
          </CardWrapper>

          <CardWrapper order={3} title="Define Notification">
            <Box
              sx={{
                padding: 1.75,
              }}
            >
              <RadioField
                label={""}
                control={control}
                fieldName={"notification.method"}
                options={notificationOptions}
                optionColor="text.primary"
                optionDirection="row"
              />
              <ShowComponent condition={selectedNotificationMethod === "email"}>
                <Box
                  sx={{
                    paddingY: 3,
                    paddingLeft: 2,
                  }}
                >
                  <Controller
                    name="notification.emails"
                    control={control}
                    rules={{
                      required: "At least one email is required",
                      validate: (value) =>
                        value.length > 0 || "Please add at least one email",
                    }}
                    render={({ field, fieldState }) => (
                      <ChipsInput
                        {...field}
                        error={fieldState.error?.message}
                        setError={setError}
                        label={"Emails"}
                        placeholder={
                          "Separate emails by commas. can add upto 5  emails"
                        }
                        limit={5}
                        validateItem={isValidEmail}
                        formatItem={(email) => email.trim().toLowerCase()}
                        getErrorMessage={(type) =>
                          type === "limit"
                            ? "To add more email IDs contact sales"
                            : "Please enter a valid email"
                        }
                      />
                    )}
                  />
                </Box>
              </ShowComponent>
              <ShowComponent condition={selectedNotificationMethod === "slack"}>
                <Stack
                  sx={{
                    padding: 3,
                    gap: 3,
                  }}
                >
                  <FormTextFieldV2
                    {...replayBlockProps()}
                    control={control}
                    required
                    placeholder="Enter webhook URL"
                    fieldName="notification.slack.webhookUrl"
                    label="Webhook URL"
                    size="small"
                    fullWidth
                  />
                  <FormTextFieldV2
                    control={control}
                    placeholder="eg., name of the slack channel it’s linked to (optional)"
                    fieldName="notification.slack.notes"
                    label="Notes"
                    size="small"
                    fullWidth
                    multiline
                    rows={4}
                  />
                </Stack>
              </ShowComponent>
              <ShowComponent
                condition={selectedNotificationMethod === "webhook"}
              >
                <Stack
                  sx={{
                    padding: 3,
                    gap: 3,
                  }}
                >
                  <FormTextFieldV2
                    {...replayBlockProps()}
                    control={control}
                    required
                    placeholder="Enter webhook URL (e.g. https://example.com/webhook)"
                    fieldName="notification.webhook.url"
                    label="Webhook URL"
                    size="small"
                    fullWidth
                  />
                </Stack>
              </ShowComponent>
              <ShowComponent
                condition={selectedNotificationMethod === "pagerduty"}
              >
                <Stack sx={{ padding: 3, gap: 3 }}>
                  <FormTextFieldV2
                    control={control}
                    required={!pagerdutyConfigured}
                    placeholder={
                      pagerdutyConfigured
                        ? "Leave empty to keep the saved key"
                        : "Enter the integration key"
                    }
                    fieldName="notification.pagerduty.routingKey"
                    label="Integration key"
                    helperText="From an Events API v2 integration of a PagerDuty service"
                    size="small"
                    fullWidth
                    fieldType="password"
                    inputProps={{ autoComplete: "new-password" }}
                  />
                </Stack>
              </ShowComponent>
              <ShowComponent
                condition={selectedNotificationMethod === "dynatrace"}
              >
                <Stack sx={{ padding: 3, gap: 3 }}>
                  <FormTextFieldV2
                    control={control}
                    required
                    placeholder="https://abc12345.live.dynatrace.com"
                    fieldName="notification.dynatrace.environmentUrl"
                    label="Environment URL"
                    size="small"
                    fullWidth
                  />
                  <FormTextFieldV2
                    control={control}
                    required={!dynatraceConfigured}
                    placeholder={
                      dynatraceConfigured
                        ? "Leave empty to keep the saved token"
                        : "Enter the API token"
                    }
                    fieldName="notification.dynatrace.apiToken"
                    label="API token"
                    helperText="An access token with the scope events.ingest"
                    size="small"
                    fullWidth
                    fieldType="password"
                    inputProps={{ autoComplete: "new-password" }}
                  />
                </Stack>
              </ShowComponent>
              {keptDestinations && (
                <Typography
                  variant="s1"
                  color="text.secondary"
                  fontWeight="fontWeightRegular"
                  data-testid="other-destinations"
                >
                  This alert also sends to {keptDestinations}. Saving keeps
                  that, unless you choose another channel.
                </Typography>
              )}
            </Box>
          </CardWrapper>
          <ThresholdPreview
            definition={buildMonitorPayload(previewThresholdValues(watch()))}
            monitorId={
              openSheetView && !duplicateAlertName ? openSheetView : undefined
            }
          />
          {submitError && (
            <Alert
              severity="error"
              role="alert"
              data-testid="alert-form-server-error"
              onClose={() => setSubmitError(null)}
            >
              {submitError}
            </Alert>
          )}
          <Stack direction={"row"} gap={1} justifyContent={"flex-end"}>
            <Button
              disabled={isCreating || isUpdating}
              onClick={() => setConfirmationModalOpen(true)}
              type="button"
              sx={{
                minWidth: "191px",
              }}
              variant="outlined"
            >
              Cancel
            </Button>
            <LoadingButton
              loading={isCreating || isUpdating}
              disabled={isCreating || isUpdating}
              type="submit"
              data-alert-form-submit={
                openSheetView
                  ? duplicateAlertName
                    ? "duplicate"
                    : "update"
                  : "create"
              }
              sx={{
                minWidth: "191px",
              }}
              variant="contained"
              color="primary"
            >
              {openSheetView
                ? duplicateAlertName
                  ? "Duplicate"
                  : "Update"
                : "Create"}{" "}
              Alert
            </LoadingButton>
          </Stack>
        </Box>
      </form>
    </Box>
  );
}

AlertSettingsForm.propTypes = {
  onThresholdTypeChange: PropTypes.func,
  setThresholdOperator: PropTypes.func,
  setWarningValue: PropTypes.func,
  setCriticalValue: PropTypes.func,
  setFormIsDirty: PropTypes.func,
  onPayloadChange: PropTypes.func,
};
