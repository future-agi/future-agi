// W7 A2 (W7-3): Evals › Create › Decision tree. The definition editor plus
// Save, which posts the tree to create-dag/ through the page's typed save
// (EvalCreatePage.handleSaveTyped). Save is disabled until the tree is valid;
// its tooltip lists the reasons. Shown only once the W7 routes are
// registered (integration).
import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import { Button, Stack, Tooltip } from "@mui/material";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import { endpoints } from "src/utils/axios";
import { validateDag } from "src/sections/common/EvalTypes/dagModel";
import { evalNameFormatError } from "../components/createNameError";
import DagDefinitionEditor from "./DagDefinitionEditor";
import { blankDag, dagRefusalOf } from "./dagEditorModel";

export default function DagEvalEditor({
  name,
  onSave,
  saving = false,
  // The tree so far, kept by the page: this editor unmounts on a tab change.
  draft = null,
  onDraftChange,
}) {
  const [dag, setDag] = useState(() => draft?.dag ?? blankDag());
  const [threshold, setThreshold] = useState(draft?.threshold ?? null);
  // The create page's right panel (its graph and Test on a row go there).
  const [aside, setAside] = useState(null);
  useEffect(() => {
    setAside(document.getElementById("typed-eval-aside"));
  }, []);
  const errors = validateDag(dag);
  // FA-EVALS-02: the same naming rule as Save Evaluation (said at the field).
  const nameFormatError = evalNameFormatError(name);
  const reasons = [
    ...(!String(name ?? "").trim()
      ? ["Give this evaluation a name before saving."]
      : []),
    ...(nameFormatError ? [nameFormatError] : []),
    ...errors,
  ];
  const save = async () => {
    try {
      await onSave(endpoints.develop.w7.createDag, {
        output_type: dag.output_type ?? "score",
        ...(threshold != null ? { pass_threshold: threshold } : {}),
        dag,
      });
    } catch (e) {
      enqueueSnackbar(dagRefusalOf(e, "Could not save"), { variant: "error" });
    }
  };
  return (
    <Stack gap={1.5}>
      <DagDefinitionEditor
        dag={dag}
        onChange={(next) => {
          setDag(next);
          onDraftChange?.({ dag: next, threshold });
        }}
        threshold={threshold}
        onThresholdChange={(next) => {
          setThreshold(next);
          onDraftChange?.({ dag, threshold: next });
        }}
        disabled={saving}
        asideTarget={aside}
      />
      <Tooltip
        title={reasons.join(" · ")}
        disableHoverListener={!reasons.length}
      >
        <span style={{ alignSelf: "flex-start" }}>
          <Button
            variant="contained"
            size="small"
            disabled={saving || reasons.length > 0}
            onClick={save}
            startIcon={<Iconify icon="solar:diskette-linear" width={14} />}
            data-testid="dag-save"
          >
            {saving ? "Saving..." : "Save decision tree"}
          </Button>
        </span>
      </Tooltip>
    </Stack>
  );
}

/** Real once the W7 routes are registered (integration). */
DagEvalEditor.ready = Boolean(endpoints.develop?.w7?.createDag);

DagEvalEditor.propTypes = {
  onSave: PropTypes.func,
  saving: PropTypes.bool,
  name: PropTypes.string,
  draft: PropTypes.object,
  onDraftChange: PropTypes.func,
};
