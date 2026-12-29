import {
  Box,
  Collapse,
  GlobalStyles,
  Tab,
  Tabs,
  Typography,
} from "@mui/material";
import PropTypes from "prop-types";
import React, { useEffect, useRef, useState } from "react";
import { ShowComponent } from "src/components/show";
import CellMarkdown from "src/sections/common/CellMarkdown";
import CustomTooltip from "src/components/tooltip";
import { VOCAB } from "src/sections/common/vocab";

/**
 * v2.1 g8 (dyncol:api-calls): an API call to a host other than this machine
 * is answered by the prototype standing in for that host; the Test result
 * says so exactly as the endpoint source's HTTP Test does.
 */
const StandInTag = ({ result }) => {
  if (!result?.simulated) return null;
  const host = result.host ?? "that host";
  return (
    <CustomTooltip
      show
      title={`Stands in for ${host} answering. The run fills exactly as a real one would.`}
      size="small"
      placement="top"
    >
      <Typography
        component="span"
        typography="s3"
        color="text.secondary"
        data-testid="api-column-test-simulated"
        sx={{
          display: "inline-block",
          mb: 0.5,
          px: 0.5,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 0.5,
        }}
      >
        {`${VOCAB.SIMULATED} · ${host}`}
      </Typography>
    </CustomTooltip>
  );
};
StandInTag.propTypes = { result: PropTypes.object };

// On a phone the drawers' row (this pane, then a full-width form) wraps so the
// Test output goes under the form, right after the Test button, instead of
// beside it. Only the pane's own row wraps, and only below sm; from sm up the
// pane keeps its 450px column to the form's left.
const PHONE_MEDIA = "@media (max-width:599.95px)";
const PHONE_QUERY = "(max-width:599.95px)";
const PANE_ROW_WRAPS = {
  [PHONE_MEDIA]: {
    "*:has(> [data-preview-add-column])": { flexWrap: "wrap" },
  },
};

const PreviewAddColumn = ({ open, previewData }) => {
  const [selectedTab, setSelectedTab] = useState("markdown");
  const paneRef = useRef(null);

  // On a phone the result lands below the form: bring it into view.
  useEffect(() => {
    if (!open || !window.matchMedia?.(PHONE_QUERY)?.matches) return;
    paneRef.current?.scrollIntoView?.({ behavior: "smooth", block: "start" });
  }, [open, previewData]);

  const handleChange = (event, newValue) => {
    setSelectedTab(newValue);
  };

  return (
    <Collapse
      in={open}
      orientation="horizontal"
      unmountOnExit
      data-preview-add-column=""
      sx={{
        [PHONE_MEDIA]: {
          order: 1,
          flexBasis: "100%",
          // Beats the inline width the horizontal Collapse animates.
          width: "100% !important",
          "& .MuiCollapse-wrapper": { width: "100%", height: "auto" },
          "& .MuiCollapse-wrapperInner": { width: "100%", height: "auto" },
        },
      }}
    >
      <GlobalStyles styles={PANE_ROW_WRAPS} />
      <Box
        ref={paneRef}
        sx={{
          borderRight: "1px solid",
          borderColor: "divider",
          padding: "20px",
          width: "450px",
          height: "100vh",
          [PHONE_MEDIA]: {
            boxSizing: "border-box",
            width: "100%",
            height: "auto",
            borderRightWidth: 0,
            borderTopWidth: "1px",
            borderTopStyle: "solid",
          },
        }}
      >
        <Box
          sx={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
          }}
        >
          <Typography fontWeight={600} color="text.secondary">
            Test output
          </Typography>
        </Box>
        <Tabs
          value={selectedTab}
          onChange={handleChange}
          aria-label="basic tabs example"
          textColor="primary"
        >
          <Tab label="Markdown" value="markdown" />
          <Tab label="Raw" value="raw" />
        </Tabs>
        <ShowComponent condition={selectedTab === "raw"}>
          <Box
            sx={{
              display: "flex",
              flexDirection: "column",
              gap: 1.5,
              paddingY: 2,
            }}
          >
            {previewData?.data?.result?.preview_results?.map((r) => (
              <Box
                key={r.row_id}
                sx={{
                  padding: "10px",
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: "8px",
                  wordWrap: "break-word",
                  whiteSpace: "normal",
                }}
              >
                <StandInTag result={r} />
                <Typography>{r.output}</Typography>
              </Box>
            ))}
          </Box>
        </ShowComponent>
        <ShowComponent condition={selectedTab === "markdown"}>
          <Box
            sx={{
              display: "flex",
              flexDirection: "column",
              gap: 1.5,
              paddingY: 2,
            }}
          >
            {previewData?.data?.result?.preview_results?.map((r) => (
              <Box
                key={r.row_id}
                sx={{
                  padding: "10px",
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: "8px",
                  wordWrap: "break-word",
                  whiteSpace: "normal",
                }}
              >
                <StandInTag result={r} />
                <CellMarkdown spacing={0} text={r.output} />
              </Box>
            ))}
          </Box>
        </ShowComponent>
      </Box>
    </Collapse>
  );
};

PreviewAddColumn.propTypes = {
  open: PropTypes.bool,
  previewData: PropTypes.any,
};

export default PreviewAddColumn;
