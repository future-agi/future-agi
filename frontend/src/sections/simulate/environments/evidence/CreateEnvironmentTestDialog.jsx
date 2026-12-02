import PropTypes from "prop-types";
import { useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  FormControlLabel,
  FormHelperText,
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
import DatasetColumnsFields from "./DatasetColumnsFields";

const PAGE_SIZE = 25;

// From Observe or a dataset: freeze the picked sessions, calls or rows as an
// import for one environment, then open its review on that environment's
// Scenarios tab. Dataset rows also need their columns and what the person says
// about where they come from. A refusal keeps the dialog and the selection,
// and says why.
export default function CreateEnvironmentTestDialog({
  open,
  onClose,
  projectId,
  datasetId,
  sourceKind,
  ids,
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
  const [columns, setColumns] = useState({
    conversation: "",
    labels: [],
    expected: "",
  });
  const [production, setProduction] = useState(false);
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
          <Button color="inherit" size="small" onClick={() => refetch()}>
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

  const onCreate = () =>
    create.mutate(
      rows
        ? {
            envId,
            datasetId,
            sourceKind,
            ids,
            columns: { ...columns, expected: columns.expected || null },
            production,
          }
        : { envId, projectId, sourceKind, ids },
      {
        onSuccess: (made) => {
          onClose();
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
      actionBtnTitle={EVIDENCE_COPY.create}
      isValid={Boolean(envId && ids.length && (!rows || columns.conversation))}
      isLoading={create.isPending}
      onSubmit={onCreate}
    >
      <Stack spacing={2}>
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          {rows
            ? EVIDENCE_COPY.datasetDialogBody(ids.length)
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
        {rows ? (
          <>
            <DatasetColumnsFields
              datasetId={datasetId}
              value={columns}
              onChange={setColumns}
            />
            <Box>
              <FormControlLabel
                control={
                  <Checkbox
                    checked={production}
                    onChange={(event) => setProduction(event.target.checked)}
                  />
                }
                label={EVIDENCE_COPY.rowsProduction}
              />
              <FormHelperText sx={{ mt: 0 }}>
                {EVIDENCE_COPY.rowsProductionHelp}
              </FormHelperText>
            </Box>
          </>
        ) : null}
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
  ids: PropTypes.arrayOf(PropTypes.string).isRequired,
};
