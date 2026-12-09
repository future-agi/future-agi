import { Box, useMediaQuery, useTheme } from "@mui/material";
import React from "react";
import ResizablePanels from "src/components/resizablePanels/ResizablePanels";
import ImportDatasetDrawer from "src/components/VariableDrawer/ImportDataset/ImportDatasetDrawer";
import VariableDrawer from "src/components/VariableDrawer/VariableDrawer";

import PromptSection from "./Playground/PromptSection";
import OutputSection from "./Playground/OutputSection/OutputSection";
import PlaygroundSpanCompare from "./Playground/SpanRerunCompare";
import { usePromptWorkbenchContext } from "./WorkbenchContext";
import { useExtractAllVariables } from "./hooks/use-extract-all-variables";
import SavePromptTemplate from "../../workbench-v2/components/SavePromptTemplate";
import { usePromptStoreShallow } from "../../workbench-v2/store/usePromptStore";
import { ChoosePromptTemplateDrawer } from "../ChoosePromptTemplateDrawer";

const Playground = () => {
  const theme = useTheme();
  const {
    promptGeneratingStatus,
    results,
    loadingPrompt,
    prompts,
    placeholders,
    setPromptsByIndex,
    modelConfig,
    setModelConfigByIndex,
    variableDrawerOpen,
    setVariableDrawerOpen,
    variableData,
    isImportDatasetDrawerOpen,
    setImportDatasetDrawerOpen,
    setVariableData,
    setPlaceholdersByIndex,
    templateFormat,
  } = usePromptWorkbenchContext();

  const {
    selectTemplateDrawerOpen,
    setSelectTemplateDrawerOpen,
    openSaveTemplate,
    setOpenSaveTemplate,
  } = usePromptStoreShallow((state) => ({
    selectTemplateDrawerOpen: state.selectTemplateDrawerOpen,
    setSelectTemplateDrawerOpen: state.setSelectTemplateDrawerOpen,
    openSaveTemplate: state.openSaveTemplate,
    setOpenSaveTemplate: state.setOpenSaveTemplate,
  }));

  const handleOpenDrawer = () => {
    setVariableDrawerOpen(false);
    setImportDatasetDrawerOpen(true);
  };

  const handleCloseDrawer = () => {
    setImportDatasetDrawerOpen(false);
    setVariableDrawerOpen(true);
  };

  const variables = useExtractAllVariables(prompts, templateFormat);
  const stacked = useMediaQuery(theme.breakpoints.down("md"));

  const promptPane = (
    <PromptSection
      prompts={prompts[0]?.prompts || []}
      setPrompts={(v) => setPromptsByIndex(0, v)}
      modelConfig={modelConfig?.[0] || {}}
      setModelConfig={(v, options) => setModelConfigByIndex(0, v, options)}
      index={0}
      placeholders={placeholders[0] || []}
      setPlaceholders={(v) => setPlaceholdersByIndex(0, v)}
    />
  );
  const outputPane = (
    <OutputSection
      results={results[0]}
      loadingPrompt={loadingPrompt}
      promptGeneratingStatus={promptGeneratingStatus[0]}
      responseFormat={modelConfig?.[0]?.responseFormat}
      outputFormat={modelConfig?.[0]?.output_format}
    />
  );

  return (
    <Box
      display="flex"
      flexDirection="column"
      gap={theme.spacing(1)}
      width="100%"
      height={stacked ? "auto" : "100%"}
      sx={{
        overflow: stacked ? "visible" : "hidden",
        flexShrink: stacked ? 0 : undefined,
        paddingX: 2,
      }}
    >
      {stacked ? (
        // Below md the two panes cannot share the width: the prompt sits
        // over the output and the whole page scrolls (PromptContainer), so
        // nothing slides under the tab bar.
        <Box
          data-testid="playground-stack"
          sx={{
            display: "flex",
            flexDirection: "column",
            gap: 2,
          }}
        >
          <Box sx={{ flexShrink: 0 }}>{promptPane}</Box>
          <Box sx={{ flexShrink: 0, minHeight: 320 }}>{outputPane}</Box>
        </Box>
      ) : (
        <Box sx={{ flex: 1, minHeight: 0, display: "flex" }}>
          <ResizablePanels
            leftPanel={<Box sx={{ paddingRight: 1 }}>{promptPane}</Box>}
            rightPanel={
              <Box sx={{ paddingLeft: 1, height: "100%" }}>{outputPane}</Box>
            }
            initialLeftWidth={65}
            minLeftWidth={30}
            maxLeftWidth={70}
          />
        </Box>
      )}
      <PlaygroundSpanCompare />
      <VariableDrawer
        open={variableDrawerOpen}
        onClose={() => setVariableDrawerOpen(false)}
        variableData={variableData}
        setVariableData={setVariableData}
        variables={variables}
        onOpenImportDatasetDrawer={handleOpenDrawer}
      />
      <ImportDatasetDrawer
        open={isImportDatasetDrawerOpen}
        onClose={handleCloseDrawer}
        variables={variables}
        setVariableData={setVariableData}
      />
      <SavePromptTemplate
        data={openSaveTemplate}
        open={Boolean(openSaveTemplate)}
        onClose={() => setOpenSaveTemplate(false)}
      />
      <ChoosePromptTemplateDrawer
        open={selectTemplateDrawerOpen}
        onClose={() => setSelectTemplateDrawerOpen(false)}
        importMode
      />
    </Box>
  );
};

export default Playground;
