import { Box, Tab, Tabs } from "@mui/material";
import React, { useEffect, useRef, useState } from "react";
import NavSection from "./nav-section";
import Actions from "./actions";
import SheetTableView from "./sheet-table-view";
import { ShowComponent } from "src/components/show";
import ConfirmDelete from "./confirm-delete";
import { enqueueSnackbar } from "notistack";
import Status from "./status";
import { useDebounce } from "src/hooks/use-debounce";
import { useParams } from "react-router";
import axios, { endpoints } from "src/utils/axios";
import { useMutation } from "@tanstack/react-query";
import { useSearchParams } from "react-router-dom";
import CreateKnowledgeBaseDrawer from "../CreateKnowledgeBase/CreateKnowledgeBaseDrawer";
import EditKnowledgeBaseNameDialog from "./edit-knowledge-base-name-dialog";
import UseInEnvironmentDialog from "../UseInEnvironmentDialog";
import SyntheticDataDrawer from "src/sections/develop/AddRowDrawer/CreateSyntheticData";
import { narrowToLoaded, withoutFile } from "./utils";

const NO_FILES = [];

const tabOptions = [
  {
    value: "name",
    label: "Name",
  },
  // {
  //   value: "logs",
  //   label: "Logs"
  // }, {
  //   value: "erros",
  //   label: "Errors"
  // },
];

export default function KnowledgeBaseSheetView() {
  const gridRef = useRef(null);
  // The latest list response for the search on screen:
  // { generation, knowledgeId, search, ids, total }. Written only by the
  // grid, and null from the moment another search or knowledge base starts
  // loading.
  const loadedResult = useRef(null);
  // The files chosen for deletion, or null when none are (see ./utils). Its
  // ids never include a file outside the loaded result.
  const [selection, setSelection] = useState(null);
  const [openDeleteDialog, setOpenDeleteDialog] = useState(false);
  const [searchQuery, setSearchQuery] = useState("");
  const debouncedSearchQuery = useDebounce(searchQuery.trim(), 300);
  const { knowledgeId } = useParams();
  const [searchParams, setSearchParams] = useSearchParams();
  const [lastUpdatedDate, setLastUpdatedDate] = useState(null);
  const [status, setStatus] = useState({
    status: "",
    status_count: 0,
  });
  const [openAddRow, setOpenAddRow] = useState(null);
  const [selectedknowledgeBaseName, setSelectedknowledgeBaseName] =
    useState(null);
  const [isFetchingData, setIsFetchingData] = useState(false);
  const [openEditDialog, setOpenEditDialog] = useState(false);
  const [syntheticDataDrawerOpen, setSyntheticDataDrawerOpen] = useState(false);
  const [environmentSelection, setEnvironmentSelection] = useState(null);
  const allRowSelected = useRef(false);
  const selectedIds = selection?.ids ?? NO_FILES;
  // Files are listed only when every selected one is loaded.
  const selectedFiles =
    selection?.rows.length === selectedIds.length ? selection.rows : NO_FILES;
  const selectedAll = Boolean(selection?.all);

  // The one check behind every way of choosing files, and behind the delete
  // itself: the loaded result belongs to this knowledge base and to the
  // search both loaded and typed, which differ while the search debounces.
  const canActOnSelection = () => {
    const loaded = loadedResult.current;
    return (
      Boolean(loaded) &&
      loaded.knowledgeId === knowledgeId &&
      loaded.search === debouncedSearchQuery &&
      loaded.search === searchQuery.trim()
    );
  };

  const clearSelection = () => {
    gridRef.current?.api?.deselectAll();
    setSelection(null);
  };

  // A refresh of the same search can only narrow the selection to the files
  // it still lists.
  const onResultLoaded = (loaded) =>
    setSelection((current) => narrowToLoaded(current, loaded));

  // A selection belongs to one knowledge base and one search; drop it when either changes.
  useEffect(() => {
    gridRef.current?.api?.deselectAll();
    setSelection(null);
    setOpenDeleteDialog(false);
  }, [searchQuery, debouncedSearchQuery, knowledgeId]);

  // However the selection empties, no row stays checked.
  useEffect(() => {
    if (!selection) gridRef.current?.api?.deselectAll();
  }, [selection]);

  const currentTab = searchParams.get("tab") || tabOptions[0]?.value;

  const handleChangeTab = (event, newValue) => {
    setSearchParams({ tab: newValue }, { replace: true }); // Update URL without reloading
  };

  // Ensure `tab` exists in the URL, otherwise set default to first tab
  useEffect(() => {
    if (!searchParams.has("tab")) {
      setSearchParams({ tab: tabOptions[0]?.value }, { replace: true });
    }
    return () => {
      setStatus({
        status: "",
        status_count: 0,
      });
      setLastUpdatedDate(null);
    };
  }, [searchParams, setSearchParams]);

  const handleRemoveSelectedFile = (rowId) => {
    if (!rowId) return;

    if (!withoutFile(selection, rowId)) {
      clearSelection();
      setOpenDeleteDialog(false);
      return;
    }
    gridRef.current?.api?.getRowNode?.(rowId)?.setSelected(false);
    setSelection((current) => withoutFile(current, rowId));
  };

  const { mutate: deleteSelectedFiles, isPending: isDeleting } = useMutation({
    mutationFn: (deletePayload) =>
      axios.delete(endpoints.knowledge.files, {
        data: {
          kb_id: knowledgeId,
          ...deletePayload,
        },
      }),
    onSuccess: (_, variables) => {
      allRowSelected.current = false;
      const filesLength = variables?.file_ids?.length ?? 0;
      const message =
        filesLength === 1
          ? "One file has been deleted."
          : `${filesLength} files have been deleted.`;

      clearSelection();
      gridRef.current?.api?.refreshServerSide();
      enqueueSnackbar(message, { variant: "success" });
      setOpenDeleteDialog(false);
    },
  });

  // Delete exactly the selected ids, and only while every one of them is in
  // the loaded result of the search on screen; never ask the server to
  // delete the whole knowledge base.
  const onDeleteFiles = () => {
    const listed = new Set(loadedResult.current?.ids);
    if (
      !canActOnSelection() ||
      selectedIds.length === 0 ||
      !selectedIds.every((id) => listed.has(id))
    ) {
      clearSelection();
      setOpenDeleteDialog(false);
      enqueueSnackbar("No files selected.", { variant: "warning" });
      return;
    }

    deleteSelectedFiles({ file_ids: [...selectedIds] });
  };

  const refreshGrid = () => {
    if (!gridRef?.current) return;
    gridRef?.current?.api?.refreshServerSide();
  };

  const handleCloseEditDialog = () => {
    setOpenEditDialog(false);
  };

  const handleCloseSyntheticDrawer = () => {
    setSyntheticDataDrawerOpen(false);
  };
  const handleOpenSyntheticDrawer = () => {
    setSyntheticDataDrawerOpen(true);
  };

  return (
    <>
      <Box
        sx={{
          minHeight: "100vh",
          background: "background.paper",
          p: "16px",
          display: "flex",
          flexDirection: "column",
          rowGap: "16px",
        }}
      >
        {/* navigation */}
        <NavSection
          refreshGrid={refreshGrid}
          isFetchingData={isFetchingData}
          lastUpdatedDate={lastUpdatedDate}
          setName={setSelectedknowledgeBaseName}
        />

        {/* search and action buttons */}
        <Actions
          excludingIds={NO_FILES}
          selectedAll={selectedAll}
          totalRows={selectedIds.length}
          allRowSelected={allRowSelected}
          setOpenEditDialog={setOpenEditDialog}
          knowledgeId={knowledgeId}
          status={status}
          searchQuery={searchQuery}
          setSearchQuery={setSearchQuery}
          setOpenDeleteDialog={setOpenDeleteDialog}
          onClearSelection={clearSelection}
          selectedFiles={selectedFiles}
          sx={{}}
          setOpenAddRow={() => setOpenAddRow(true)}
          handleOpenSyntheticDrawer={handleOpenSyntheticDrawer}
          handleCloseSyntheticDrawer={handleCloseSyntheticDrawer}
          onUseInEnvironment={(fileIds) =>
            setEnvironmentSelection({
              kb_id: knowledgeId,
              ...(fileIds ? { file_ids: fileIds } : { whole_collection: true }),
            })
          }
        />

        {/* tasks section */}
        <Box sx={{ borderBottom: 1, borderColor: "divider" }}>
          <Tabs sx={{ boxShadow: "none" }}
            value={currentTab}
            onChange={handleChangeTab}
            aria-label="basic tabs example"
          >
            {tabOptions.map((option, index) => (
              <Tab key={index} label={option.label} value={option.value} />
            ))}
          </Tabs>
        </Box>
        {/* status */}
        {(status?.status === "Processing" || status?.status === "Deleting") && (
          <Status status={status} />
        )}

        <ShowComponent condition={currentTab === "name"}>
          <SheetTableView
            setIsFetchingData={setIsFetchingData}
            setStatus={setStatus}
            setLastUpdatedDate={setLastUpdatedDate}
            knowledgeId={knowledgeId}
            debouncedSearchQuery={debouncedSearchQuery}
            ref={gridRef}
            loadedResult={loadedResult}
            selection={selection}
            setSelection={setSelection}
            canActOnSelection={canActOnSelection}
            clearSelection={clearSelection}
            onResultLoaded={onResultLoaded}
            status={status?.status}
          />
        </ShowComponent>
      </Box>
      <ConfirmDelete
        excludingIds={NO_FILES}
        selectedAll={selectedAll}
        totalRows={selectedIds.length}
        onConfirm={onDeleteFiles}
        isLoading={isDeleting}
        selectedFiles={selectedFiles}
        open={openDeleteDialog}
        onClose={() => setOpenDeleteDialog(false)}
        handleRemoveSelectedFile={handleRemoveSelectedFile}
      />
      <CreateKnowledgeBaseDrawer
        open={openAddRow}
        onClose={() => setOpenAddRow(null)}
        refreshGrid={refreshGrid}
        data={{ name: selectedknowledgeBaseName?.label }}
      />
      <EditKnowledgeBaseNameDialog
        knowledgeId={knowledgeId}
        open={openEditDialog}
        onClose={handleCloseEditDialog}
      />
      <UseInEnvironmentDialog
        open={Boolean(environmentSelection)}
        onClose={() => setEnvironmentSelection(null)}
        selection={environmentSelection || undefined}
      />
      <SyntheticDataDrawer
        knowledgeId={knowledgeId}
        open={syntheticDataDrawerOpen}
        onClose={() => {
          handleCloseSyntheticDrawer();
        }}
        datasetId={null}
        refreshGrid={refreshGrid}
      />
    </>
  );
}
