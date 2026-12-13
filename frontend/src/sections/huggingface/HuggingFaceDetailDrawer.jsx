import React, { useEffect } from "react";
import PropTypes from "prop-types";
import { Drawer, IconButton } from "@mui/material";
import { useWatch } from "react-hook-form";
import Iconify from "src/components/iconify";
import HuggingDetailForm from "./HuggingDetailForm";
import { coveredDrawerSx, useDrawerCovered } from "src/hooks/use-drawer-stack";

const HuggingFaceDetailDrawer = ({
  show,
  getValues,
  control,
  huggingFaceDetail,
  watch,
  subsetOptions,
  splitOptions,
  onSubmit,
  onClose,
  isLoadingCreateDataset,
  showNameField,
  huggingFaceDatasetConfigError,
  config,
  setValue,
  revision,
  onRevision,
  targetDatasetId,
}) => {
  const subset = useWatch({ control, name: "huggingface_dataset_config" });
  const split = useWatch({ control, name: "huggingface_dataset_split" });
  const numRowsOf = (c, sp) => config?.dataset_info?.num_rows?.[c]?.[sp];
  const hasConfig = Boolean(config);

  // W3-7: on open and on a revision change, keep the config and split
  // when the revision has them (else its first ones) and import the whole
  // split (the number can be lowered).
  useEffect(() => {
    if (!show || !config) return;
    const byConfig = config.dataset_info?.num_rows ?? {};
    const current = getValues();
    const nextConfig =
      current.huggingface_dataset_config &&
      byConfig[current.huggingface_dataset_config]
        ? current.huggingface_dataset_config
        : Object.keys(byConfig)[0] ?? "";
    const splits = Object.keys(byConfig[nextConfig] ?? {});
    const nextSplit =
      current.huggingface_dataset_split &&
      splits.includes(current.huggingface_dataset_split)
        ? current.huggingface_dataset_split
        : splits[0] ?? "";
    // A config answer without row counts keeps the options-based choices.
    if (nextConfig) setValue("huggingface_dataset_config", nextConfig);
    if (nextSplit) setValue("huggingface_dataset_split", nextSplit);
    const n = numRowsOf(nextConfig, nextSplit);
    if (n != null) setValue("num_rows", n);
    // Runs on open, when the config first loads and on a revision change;
    // a refresh of the same revision keeps every edit, including the rows.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [show, hasConfig, config?.revision, config?.dataset_info?.revision]);

  // A typed or edited name stays; a name that loads late still fills an
  // empty field.
  useEffect(() => {
    if (!show) return;
    if (
      showNameField &&
      huggingFaceDetail?.name &&
      !String(getValues("name") ?? "").trim()
    ) {
      setValue("name", huggingFaceDetail.name);
    }
  }, [show, showNameField, huggingFaceDetail?.name, getValues, setValue]);

  // Options can arrive after the drawer opens and recompute on refresh. Keep
  // a subset and split that are still offered; replace one that is not.
  useEffect(() => {
    if (!show) return;

    const currentSubset = getValues("huggingface_dataset_config");
    if (
      subsetOptions?.length > 0 &&
      !subsetOptions.some(({ value }) => value === currentSubset)
    ) {
      setValue("huggingface_dataset_config", subsetOptions[0].value);
    }

    const currentSplit = getValues("huggingface_dataset_split");
    if (
      splitOptions?.length > 0 &&
      !splitOptions.some(({ value }) => value === currentSplit)
    ) {
      setValue("huggingface_dataset_split", splitOptions[0].value);
    }
  }, [show, getValues, setValue, subsetOptions, splitOptions]);

  useEffect(() => {
    if (!show) return;

    // Initialize on open, not on options refresh while the user is editing.
    const currentRowCount = getValues("num_rows");
    if (
      currentRowCount === undefined ||
      currentRowCount === null ||
      currentRowCount === ""
    ) {
      setValue("num_rows", 1);
    }
  }, [show, getValues, setValue]);

  // A config without the chosen split moves to its first split.
  useEffect(() => {
    if (!show || !config || !subset) return;
    const splits = Object.keys(config.dataset_info?.num_rows?.[subset] ?? {});
    if (split && splits.includes(split)) return;
    if (splits[0]) setValue("huggingface_dataset_split", splits[0]);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [subset]);

  // Choosing a split imports all of it unless the number is changed after.
  useEffect(() => {
    if (!show || !subset || !split) return;
    const n = numRowsOf(subset, split);
    if (n != null) setValue("num_rows", n);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [subset, split]);
  const covered = useDrawerCovered(show);

  return (
    <Drawer
      sx={coveredDrawerSx(covered)}
      open={show}
      onClose={onClose}
      anchor="right"
      slotProps={{
        backdrop: { invisible: true },
      }}
      PaperProps={{
        sx: { width: 1, maxWidth: 640 },
      }}
    >
      <IconButton
        onClick={onClose}
        sx={{ position: "absolute", top: "12px", right: "12px" }}
      >
        <Iconify icon="solar:close-linear" />
      </IconButton>
      <HuggingDetailForm
        control={control}
        huggingFaceDetail={huggingFaceDetail}
        watch={watch}
        subsetOptions={subsetOptions}
        splitOptions={splitOptions}
        onSubmit={onSubmit}
        onClose={onClose}
        isLoadingCreateDataset={isLoadingCreateDataset}
        showNameField={showNameField}
        huggingFaceDatasetConfigError={huggingFaceDatasetConfigError}
        config={config}
        revision={revision}
        onRevision={onRevision}
        targetDatasetId={targetDatasetId}
      />
    </Drawer>
  );
};

HuggingFaceDetailDrawer.propTypes = {
  show: PropTypes.bool.isRequired,
  setShow: PropTypes.func.isRequired,
  getValues: PropTypes.func.isRequired,
  control: PropTypes.object.isRequired,
  huggingFaceDetail: PropTypes.object,
  watch: PropTypes.func.isRequired,
  subsetOptions: PropTypes.array.isRequired,
  splitOptions: PropTypes.array.isRequired,
  onSubmit: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
  isLoadingCreateDataset: PropTypes.bool.isRequired,
  showNameField: PropTypes.bool.isRequired,
  huggingFaceDatasetConfigError: PropTypes.string,
  config: PropTypes.object,
  setValue: PropTypes.func.isRequired,
  revision: PropTypes.string,
  onRevision: PropTypes.func,
  targetDatasetId: PropTypes.string,
};

export default HuggingFaceDetailDrawer;
