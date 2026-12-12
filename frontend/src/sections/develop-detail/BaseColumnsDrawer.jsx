import React, { useEffect, useId, useState } from "react";
import { flushSync } from "react-dom";
import {
  Box,
  Button,
  Drawer,
  IconButton,
  Radio,
  RadioGroup,
  Typography,
} from "@mui/material";
import PropTypes from "prop-types";
import Iconify from "src/components/iconify";
import { useMutation } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import CompareDrawerSkeleton from "./Common/CompareDrawerSkeleton";
import { useNavigate } from "react-router";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import CompareDatasetSummaryIcon from "./DatasetSummaryTab/CompareDatasetSummaryIcon";
import { coveredDrawerSx, useDrawerCovered } from "src/hooks/use-drawer-stack";
import { rightDrawerLayer, rightDrawerPaperWidth } from "src/utils/drawerLayer";

const BaseColumnDrawer = ({
  baseColumnDrawerVisible,
  selectedDatasets,
  onBaseColumnDrawerClose,
  onCompareDatasetDrawerClose,
  setIsCompareDataset,
  setCurrentTab,
  selectedValue,
  setSelectedValue,
  selectedDatasetsValues,
  compareFromOutside = false,
  setIsCommonColumn,
  commitSelections,
  setIsChooseWinnerButtonVisible,
}) => {
  const baseColumnsLabelId = useId();
  const [searchQuery, setSearchQuery] = useState("");
  const [baseColumnsData, setBaseColumnsData] = useState([]);
  const [loading, setLoading] = useState(false);
  const [isDataLoaded, setIsDataLoaded] = useState(false);
  const [selectedValueBase, setSelectedValueBase] = useState("");

  const navigate = useNavigate();

  const { mutate: getBaseColumn } = useMutation({
    mutationFn: () => {
      setLoading(true);
      setIsDataLoaded(false);
      return axios.get(endpoints.dataset.baseColumndata, {
        params: { dataset_ids: selectedDatasets },
        paramsSerializer: (params) => {
          const searchParams = new URLSearchParams();
          if (params.dataset_ids && Array.isArray(params.dataset_ids)) {
            params.dataset_ids.forEach((id) => {
              searchParams.append("dataset_ids", id);
            });
          }
          return searchParams.toString();
        },
      });
    },
    onSuccess: (data) => {
      const baseColumns = data?.data?.result?.base_columns || [];
      setBaseColumnsData(baseColumns);
      setIsDataLoaded(true);
      setLoading(false);
    },
    onError: () => {
      setBaseColumnsData([]);
      setIsDataLoaded(true);
      setLoading(false);
    },
  });

  const selectedDatasetIdsKey = selectedDatasets?.join(",") || "";

  useEffect(() => {
    if (!baseColumnDrawerVisible || !selectedDatasetIdsKey) return;
    getBaseColumn();
  }, [baseColumnDrawerVisible, selectedDatasetIdsKey, getBaseColumn]);

  // Filter base columns based on search query
  const filteredBaseColumns = baseColumnsData.filter((column) =>
    column.toLowerCase().includes(searchQuery.toLowerCase()),
  );

  const handleBack = () => {
    onBaseColumnDrawerClose();
    compareFromOutside ? setSelectedValueBase(null) : setSelectedValue?.(null);
  };

  // Close dismisses the flow. Close the active panel first so each drawer
  // can restore focus to its own opener in turn.
  const handleClose = () => {
    if (onCompareDatasetDrawerClose) {
      flushSync(handleBack);
      onCompareDatasetDrawerClose();
    } else {
      handleBack();
    }
  };

  const covered = useDrawerCovered(baseColumnDrawerVisible);
  const drawerPaddingX = { xs: 2, sm: 1.5 };
  return (
    <>
      {/* The panel used to sit docked in the page, as an empty flex item;
          this keeps that item so the page around it lays out as before. */}
      <Box sx={{ flex: "0 0 auto" }} />
      <Drawer
        anchor="right"
        open={baseColumnDrawerVisible}
        // A dialog of its own, on top of the Compare datasets drawer it is
        // opened from: it takes focus, keeps Tab inside, closes on Escape and
        // gives focus back. Docked in the page it sat inside the part the
        // open Compare datasets drawer hides from assistive technology.
        variant="temporary"
        elevation={0}
        sx={[
          // Looks as it did docked: the divider edge, no shadow.
          {
            "& .MuiDrawer-paper": {
              borderLeft: "1px solid",
              borderColor: "divider",
              boxShadow: "none",
            },
          },
          coveredDrawerSx(covered) ?? {},
        ]}
        onClose={(_, reason) => {
          // Escape dismisses only the active dialog and returns to its Open button.
          if (reason === "escapeKeyDown") handleBack();
          else handleClose();
        }}
        PaperProps={{
          role: "dialog",
          "aria-modal": true,
          "aria-labelledby": baseColumnsLabelId,
          sx: {
            // The whole screen on a phone, 35% from sm up.
            width: rightDrawerPaperWidth("35%"),
            height: "100vh",
            position: "fixed",
            // Below md above the app's top bar, so the title and Close show.
            zIndex: (theme) => rightDrawerLayer(theme, 20),
            borderRadius: "8px",
            backgroundColor: "background.paper",
            overflow: "hidden",
            display: "flex",
            flexDirection: "column",
          },
        }}
        ModalProps={{
          // The page behind keeps its scrollbar, as when the panel was docked.
          disableScrollLock: true,
          BackdropProps: {
            style: { backgroundColor: "transparent" },
          },
        }}
      >
        {/* Header Section */}
        <Box sx={{ px: drawerPaddingX, paddingTop: 1.5 }}>
          <Box
            sx={{
              display: "flex",
              justifyContent: "space-between",
              alignItems: "center",
            }}
          >
            <Typography
              id={baseColumnsLabelId}
              sx={{ fontWeight: 500, fontSize: "16px", color: "text.primary" }}
            >
              Select Base Columns
            </Typography>
            <IconButton aria-label="Close" onClick={handleClose}>
              <Iconify icon="solar:close-linear" />
            </IconButton>
          </Box>
          {selectedDatasetsValues?.length > 0 && (
            <Box
              sx={{
                backgroundColor: "background.neutral",
                padding: "12px",
                marginTop: 2,
              }}
            >
              <Box
                sx={{
                  backgroundColor: "background.paper",
                  borderRadius: "8px",
                  border: "1px solid",
                  borderColor: "divider",
                  padding: "12px",
                  display: "flex",
                  flexDirection: "column",
                  gap: 1,
                }}
              >
                <Typography typography={"s1"} fontWeight={"fontWeightRegular"}>
                  Selected datasets:
                </Typography>
                {selectedDatasetsValues?.map((item, index) => (
                  <Box key={index} display="flex" gap={0.5}>
                    <CompareDatasetSummaryIcon index={index} />
                    <Typography
                      typography={"s2"}
                      fontWeight={"fontWeightRegular"}
                      display="flex"
                      gap={1}
                    >
                      {item}
                    </Typography>
                  </Box>
                ))}
              </Box>
            </Box>
          )}
          <Typography
            typography={"s1"}
            fontWeight={"fontWeightRegular"}
            marginTop={2}
          >
            Base column will be common across all datasets
          </Typography>

          {/* Search Input */}
          {filteredBaseColumns?.length > 0 && (
            <FormSearchField
              fullWidth
              size="small"
              placeholder="Search"
              sx={{
                marginTop: 3,
                marginBottom: 2,
                "& .MuiOutlinedInput-root": {
                  borderRadius: "6px",
                },
              }}
              searchQuery={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
            />
          )}
        </Box>

        {/* Scrollable List */}
        {loading ? (
          <CompareDrawerSkeleton />
        ) : (
          <>
            <Box sx={{ flexGrow: 1, overflowY: "auto", px: drawerPaddingX }}>
              <RadioGroup
                aria-labelledby={baseColumnsLabelId}
                value={compareFromOutside ? selectedValueBase : selectedValue}
                onChange={(e) =>
                  compareFromOutside
                    ? setSelectedValueBase(e.target.value)
                    : setSelectedValue(e.target.value)
                }
              >
                {filteredBaseColumns?.length > 0 ? (
                  filteredBaseColumns?.map((val, index) => (
                    <Box
                      key={index}
                      sx={{
                        border: "1px solid var(--border-light)",
                        marginBottom: 2.2,
                        borderRadius: "8px",
                        display: "flex",
                        alignItems: "center",
                        cursor: "pointer",
                      }}
                      onClick={() =>
                        compareFromOutside
                          ? setSelectedValueBase(val)
                          : setSelectedValue(val)
                      }
                    >
                      <Radio
                        value={val}
                        inputProps={{
                          "aria-labelledby": `${baseColumnsLabelId}-${index}`,
                        }}
                        sx={{
                          "&:hover": { backgroundColor: "transparent" },
                        }}
                      />
                      <Typography
                        id={`${baseColumnsLabelId}-${index}`}
                        sx={{
                          color: "text.primary",
                          fontWeight: 400,
                          fontSize: "12px",
                        }}
                      >
                        {val}
                      </Typography>
                    </Box>
                  ))
                ) : selectedDatasetsValues?.length > 0 ? (
                  <Box
                    sx={{
                      marginTop: "16px",
                      borderRadius: "4px",
                      backgroundColor: "status.info.bg",
                      border: "1px solid",
                      borderColor: "status.info.border",
                      padding: "12px",
                    }}
                  >
                    <Typography
                      typography={"s1"}
                      fontWeight={"fontWeightSemiBold"}
                      color="status.info.fg"
                    >
                      There are no common columns to compare
                    </Typography>
                  </Box>
                ) : (
                  <Box
                    sx={{
                      height: "70vh",
                      marginTop: 2,
                      display: "flex",
                      justifyContent: "center",
                      alignItems: "center",
                    }}
                  >
                    <Typography
                      sx={{
                        color: "text.primary",
                        fontWeight: 500,
                        fontSize: "16px",
                      }}
                    >
                      There are no common columns to compare
                    </Typography>
                  </Box>
                )}
              </RadioGroup>
            </Box>

            {/* Fixed Button Section */}
            <Box
              sx={{
                position: "sticky",
                bottom: 0,
                backgroundColor: "background.paper",
                px: drawerPaddingX,
                paddingY: 2,
              }}
            >
              <Button
                sx={{
                  width: "49%",
                  color: "text.secondary",
                }}
                variant="outlined"
                onClick={handleBack}
              >
                Back
              </Button>
              <Button
                sx={{
                  width: "49%",
                  marginLeft: "2%",
                }}
                variant="contained"
                color="primary"
                disabled={
                  compareFromOutside
                    ? isDataLoaded &&
                      filteredBaseColumns.length > 0 &&
                      !selectedValueBase
                    : isDataLoaded &&
                      filteredBaseColumns.length > 0 &&
                      !selectedValue
                }
                onClick={() => {
                  // Commit all pending selections when Compare is clicked
                  if (commitSelections) {
                    commitSelections();
                  }
                  if (compareFromOutside) {
                    navigate(`/dashboard/develop/${selectedDatasets[0]}/`, {
                      state: {
                        isCompare: true,
                        selectedDatasets: selectedDatasets,
                        baseColumn: selectedValueBase,
                        selectedDatasetsValues: selectedDatasetsValues,
                        compareFromOutside: compareFromOutside,
                        isCommonColumn:
                          filteredBaseColumns.length > 0 ? true : false,
                      },
                    });
                  } else {
                    setIsCompareDataset(true);
                    onBaseColumnDrawerClose();
                    onCompareDatasetDrawerClose();
                    setCurrentTab("summary");
                    filteredBaseColumns.length > 0
                      ? setIsCommonColumn(true)
                      : setIsCommonColumn(false);
                    filteredBaseColumns.length == 0 &&
                      setIsChooseWinnerButtonVisible(false);
                  }
                }}
              >
                Compare
              </Button>
            </Box>
          </>
        )}
      </Drawer>
    </>
  );
};

BaseColumnDrawer.propTypes = {
  selectedDatasetsValues: PropTypes.array,
  compareFromOutside: PropTypes.bool,
  setCurrentTab: PropTypes.func,
  setIsCompareDataset: PropTypes.func,
  onCompareDatasetDrawerClose: PropTypes.func,
  baseColumnDrawerVisible: PropTypes.bool,
  selectedDatasets: PropTypes.array,
  onBaseColumnDrawerClose: PropTypes.func,
  selectedValue: PropTypes.string,
  setSelectedValue: PropTypes.func,
  compareOuter: PropTypes.bool,
  setIsCommonColumn: PropTypes.func,
  commitSelections: PropTypes.func,
  setIsChooseWinnerButtonVisible: PropTypes.func,
};

export default BaseColumnDrawer;
