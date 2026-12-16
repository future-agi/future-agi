import PropTypes from "prop-types";
import { useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Alert,
  Button,
  MenuItem,
  Pagination,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import ContentSkeleton from "src/components/content-skeleton";
import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import { paths } from "src/routes/paths";
import { useDebounce } from "src/hooks/use-debounce";
import { useMyEnvironments } from "src/api/simulate-environments/environments";
import { useCreateEvidenceImport } from "src/api/simulate-environments/evidenceImports";
import { EVIDENCE_COPY, IMPORT_PARAM, errorText } from "./evidence.constants";
import { ADD_PARAM } from "./sourcePanel";

const PAGE_SIZE = 25;

// Pick the environment for evidence picked outside it.
// Dataset rows: the environment is the only thing asked here. Continue opens
// that environment's Add scenarios drawer on the dataset, with the rows
// ticked; the columns are set there, in the one mapping UI.
// Observe sessions or calls: the import is created here and its review opens
// on the environment's Scenarios tab. A refusal keeps the dialog and says why.
export default function CreateEnvironmentTestDialog({
  open,
  onClose,
  projectId,
  datasetId,
  sourceKind,
  ids,
  selectedAllRows = false,
}) {
  const rows = sourceKind === "dataset";
  const navigate = useNavigate();
  const [page, setPage] = useState(1);
  const [search, setSearch] = useState("");
  const term = useDebounce(search.trim(), 300);
  const { data, isError, refetch, isPlaceholderData } = useMyEnvironments({
    page: page - 1,
    pageSize: PAGE_SIZE,
    filters: { search: term },
  });
  const create = useCreateEvidenceImport();
  const [envId, setEnvId] = useState("");
  const environments = data?.rows ?? [];

  // "None yet" only once the list has answered; until then, or when it fails,
  // the dialog says so instead.
  const loadingPage = isPlaceholderData || search.trim() !== term;
  const pages = Math.ceil((data?.total ?? 0) / PAGE_SIZE);
  let picker;
  if (environments.length && !loadingPage) {
    picker = (
      <TextField
        select
        size="small"
        label={EVIDENCE_COPY.environmentLabel}
        value={envId}
        onChange={(event) => setEnvId(event.target.value)}
        inputProps={{ "data-testid": "evidence-environment" }}
      >
        {environments.map((one) => (
          <MenuItem key={one.id} value={one.id}>
            {one.name || one.id}
          </MenuItem>
        ))}
      </TextField>
    );
  } else if (isError) {
    picker = (
      <Alert
        severity="error"
        action={
          <Button variant="outlined" color="inherit" size="small" onClick={() => refetch()}>
            {EVIDENCE_COPY.retry}
          </Button>
        }
      >
        {EVIDENCE_COPY.environmentsError}
      </Alert>
    );
  } else if (!data || loadingPage) {
    picker = (
      <ContentSkeleton
        variant="rows"
        rows={1}
        label={EVIDENCE_COPY.environmentsLoading}
      />
    );
  } else {
    picker = (
      <Alert severity="info">
        {term ? "No matching environments." : EVIDENCE_COPY.noEnvironments}
      </Alert>
    );
  }

  // The drawer reads `?add=` and the rows from router state (sourcePanel).
  const handOff = () => {
    onClose?.();
    navigate(
      `${paths.dashboard.simulate.environments.workspaceTab(envId, "scenarios")}&${ADD_PARAM}=dataset&dataset=${encodeURIComponent(datasetId)}`,
      {
        state: {
          source: "dataset",
          row_ids: ids,
          selected_all_rows: selectedAllRows,
        },
      },
    );
  };

  const onCreate = () =>
    create.mutate(
      { envId, projectId, sourceKind, ids },
      {
        onSuccess: (made) => {
          onClose?.();
          navigate(
            `${paths.dashboard.simulate.environments.workspaceTab(envId, "scenarios")}&${IMPORT_PARAM}=${made.id}`,
          );
        },
      },
    );

  return (
    // A short form: the design system's form dialog, md 560.
    <ModalWrapper
      open={open}
      onClose={onClose}
      title={EVIDENCE_COPY.dialogTitle}
      actionBtnTitle={rows ? EVIDENCE_COPY.continue : EVIDENCE_COPY.create}
      isValid={Boolean(envId && (rows || ids.length))}
      isLoading={create.isPending}
      onSubmit={rows ? handOff : onCreate}
    >
      <Stack spacing={2}>
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          {rows
            ? EVIDENCE_COPY.datasetDialogBody
            : EVIDENCE_COPY.dialogBody(ids.length, sourceKind)}
        </Typography>
        <TextField
          size="small"
          label="Search environments by name or ID"
          value={search}
          onChange={(event) => {
            setSearch(event.target.value);
            setPage(1);
            setEnvId("");
          }}
        />
        {picker}
        {pages > 1 && (
          <Pagination
            count={pages}
            page={page}
            disabled={loadingPage}
            onChange={(_, nextPage) => {
              setPage(nextPage);
              setEnvId("");
            }}
          />
        )}
        {create.error ? (
          <Alert severity="error">{errorText(create.error)}</Alert>
        ) : null}
      </Stack>
    </ModalWrapper>
  );
}

CreateEnvironmentTestDialog.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  projectId: PropTypes.string,
  datasetId: PropTypes.string,
  sourceKind: PropTypes.oneOf(["session", "call", "dataset"]).isRequired,
  // Dataset rows under selectedAllRows: the rows left out.
  ids: PropTypes.arrayOf(PropTypes.string).isRequired,
  selectedAllRows: PropTypes.bool,
};
