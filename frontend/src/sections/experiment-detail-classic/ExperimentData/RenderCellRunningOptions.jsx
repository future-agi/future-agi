import React, { useContext, useEffect, useMemo, useState } from "react";
import PropTypes from "prop-types";
import {
  FormControlLabel,
  Stack,
  Typography,
  FormControl,
  RadioGroup,
  Radio,
} from "@mui/material";
import { useMutation, useQuery } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";

import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import axios, { endpoints } from "src/utils/axios";
import { useParams } from "react-router";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import { runAllowed } from "src/sections/common/Access/accessModel";
import useDatasetAccess from "src/sections/common/Access/useDatasetAccess";
import { readExperimentRowCount } from "../ClassicHttpRetry";
import {
  rerunColumnLines,
  rerunColumnNames,
  rerunColumnTitle,
  rerunSourceIdsOf,
} from "./rerunColumns";
import { useRerunColumnInExperimentStoreShallow } from "./states";

const RERUN_OPTIONS = {
  ALL: "all",
  FAILED_ONLY: "failed_only",
};

/**
 * Re run of one whole output column. While it is mounted, the column headers
 * offer Re run on the outputs that can be run again by this person; a click
 * opens this confirm, which names the column, its number of cells and that
 * model calls cost money.
 */
const RenderCellRunningOptions = ({ columns, detail, onStarted }) => {
  const [rerunType, setRerunType] = useState(RERUN_OPTIONS.ALL);
  const { experimentId } = useParams();
  const role = useContext(AuthContext)?.role;
  const access = useDatasetAccess(detail?.dataset_id);
  const mayRun = runAllowed(
    access,
    Boolean(RolePermission.PROTOTYPING[PERMISSIONS.RUN_EXP][role]),
  );
  const sourceId = useRerunColumnInExperimentStoreShallow(
    (state) => state.selectedSourceId,
  );
  const setSourceId = useRerunColumnInExperimentStoreShallow(
    (state) => state.setSelectedSourceId,
  );
  const setRerunSourceIds = useRerunColumnInExperimentStoreShallow(
    (state) => state.setRerunSourceIds,
  );

  const sourceIds = useMemo(
    () => rerunSourceIdsOf(columns, detail, mayRun),
    [columns, detail, mayRun],
  );
  useEffect(() => {
    setRerunSourceIds(sourceIds);
  }, [sourceIds, setRerunSourceIds]);
  // Nothing is offered, or stays chosen, once this view is gone.
  useEffect(
    () => () => {
      setRerunSourceIds([]);
      setSourceId(null);
    },
    [setRerunSourceIds, setSourceId],
  );

  const names = rerunColumnNames(columns, sourceId);
  const open = Boolean(sourceId) && names.length > 0;
  const failedOnly = rerunType === RERUN_OPTIONS.FAILED_ONLY;
  const onClose = () => {
    setSourceId(null);
    setRerunType(RERUN_OPTIONS.ALL);
  };

  // Every row of the experiment, not only those the Search box leaves.
  const { data: rows = null, isLoading: isCounting } = useQuery({
    queryKey: ["experiment-classic-row-count", experimentId],
    queryFn: () => readExperimentRowCount(experimentId),
    enabled: open,
    staleTime: 0,
    retry: false,
    meta: { errorHandled: true },
  });

  const { mutate: handleRerun, isPending } = useMutation({
    mutationFn: () =>
      axios.post(
        endpoints.develop.experiment.reRunExperimentCell(experimentId),
        { source_ids: [sourceId], failed_only: failedOnly },
      ),
    onSuccess: (response) => {
      const result = response?.data?.result;
      onClose();
      // With no failed cell the server starts nothing and says so.
      enqueueSnackbar(result?.message ?? "Column rerun has started.", {
        variant: result?.workflow_id ? "success" : "info",
      });
      onStarted?.();
    },
  });

  if (!open) return null;
  return (
    <ModalWrapper
      open
      onClose={onClose}
      title={rerunColumnTitle(names)}
      actionBtnTitle="Re-run"
      onSubmit={() => handleRerun()}
      isLoading={isPending}
      isValid={!isCounting}
    >
      <Stack spacing={0.5} data-testid="column-rerun-lines">
        {!isCounting &&
          rerunColumnLines({ names, rows, failedOnly }).map((line) => (
            <Typography key={line} typography="s1" color="text.secondary">
              {line}
            </Typography>
          ))}
      </Stack>
      {/* Rerun Type Radio Group */}
      <FormControl>
        <RadioGroup
          name="rerun-options"
          value={rerunType}
          onChange={(e) => setRerunType(e.target.value)}
        >
          <FormControlLabel
            value={RERUN_OPTIONS.ALL}
            control={<Radio />}
            label={
              <Typography variant="s1" fontWeight="fontWeightMedium">
                Run all cells in the column
              </Typography>
            }
          />
          <FormControlLabel
            value={RERUN_OPTIONS.FAILED_ONLY}
            control={<Radio />}
            label={
              <Typography variant="s1" fontWeight="fontWeightMedium">
                Run only the rows that errored or failed a check
              </Typography>
            }
          />
        </RadioGroup>
      </FormControl>
    </ModalWrapper>
  );
};

RenderCellRunningOptions.propTypes = {
  // column_config of the rows read
  columns: PropTypes.array,
  // the experiment detail; nothing is offered until it is read
  detail: PropTypes.object,
  onStarted: PropTypes.func,
};

export default RenderCellRunningOptions;
