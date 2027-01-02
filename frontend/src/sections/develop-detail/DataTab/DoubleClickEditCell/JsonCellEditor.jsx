import React, {
  useState,
  forwardRef,
  useImperativeHandle,
  useEffect,
  useMemo,
  useRef,
} from "react";
import PropTypes from "prop-types";
import * as TexteaJsonViewer from "@textea/json-viewer";
import { Box, Button, Stack, TextField, useTheme } from "@mui/material";
import { Icon } from "@iconify/react";
import { JSON_MEDIA_VALUE_TYPES } from "src/components/custom-json-viewer/jsonMediaValueTypes";
import { clampPopupToViewport } from "../DataGrid/postProcessDatasetPopup";
import EditJson from "./EditJson";

const optionalExport = (mod, key) =>
  Object.keys(mod).includes(key) ? mod[key] : undefined;

const { JsonViewer } = TexteaJsonViewer;
const defineDataType = optionalExport(TexteaJsonViewer, "defineDataType");
const stringType = optionalExport(TexteaJsonViewer, "stringType");

const EDITABLE_JSON_MEDIA_VALUE_TYPES =
  typeof defineDataType === "function"
    ? JSON_MEDIA_VALUE_TYPES.map((type) =>
        defineDataType({
          ...(stringType || {}),
          is: type.is,
          Component: type.Component,
        }),
      )
    : JSON_MEDIA_VALUE_TYPES;

const JsonCellEditor = forwardRef((props, ref) => {
  const theme = useTheme();
  // The editor holds the cell's own value. Plain values, text and arrays are
  // never wrapped, so both commit paths save the shape the cell already had.
  const initialValue = useMemo(() => {
    // Handle empty/null/undefined values
    if (
      props.value === undefined ||
      props.value === null ||
      props.value === ""
    ) {
      return {};
    }

    // If already an object, use directly
    if (typeof props.value === "object" && props.value !== null) {
      return props.value;
    }

    const strValue = String(props.value);

    // Try JSON parse
    try {
      return JSON.parse(strValue);
    } catch {
      // Not JSON: edit the raw text as a string
      return strValue;
    }
  }, [props.value]);

  const wasOriginallyEmpty =
    props.value === undefined || props.value === null || props.value === "";

  const [value, setValue] = useState(initialValue);
  const [showAddField, setShowAddField] = useState(false);
  const [addPath, setAddPath] = useState([]);
  const [newKey, setNewKey] = useState("");
  const [newValue, setNewValue] = useState("");
  const [rawMode, setRawMode] = useState(false);
  const rootRef = useRef(null);
  const rawEditorRef = useRef(null);
  const dirtyRef = useRef(false);
  const originalValueRef = useRef(
    wasOriginallyEmpty ? "" : JSON.stringify(initialValue),
  );
  const [keyExistsError, setKeyExistsError] = useState(false);

  const addTarget = useMemo(() => {
    let cur = value;
    for (const seg of addPath) {
      if (cur == null || typeof cur !== "object") return null;
      cur = cur[seg];
    }
    return cur;
  }, [value, addPath]);
  const isAddingToArray = Array.isArray(addTarget);

  // Keep the empty-object editing affordance out of both commit paths.
  const hasDisplayRoot =
    value !== null &&
    typeof value === "object" &&
    !Array.isArray(value) &&
    Object.keys(value).length === 0;
  const displayValue = hasDisplayRoot ? { root: value } : value;
  const toValuePath = (path) =>
    hasDisplayRoot && path[0] === "root" ? path.slice(1) : path;

  const triggerValueChange = (nextValue = value) => {
    const jsonString =
      nextValue === "" && dirtyRef.current
        ? ""
        : !dirtyRef.current && wasOriginallyEmpty
          ? ""
          : JSON.stringify(nextValue);

    if (
      jsonString !== originalValueRef.current &&
      props.colDef?.cellEditorParams?.onCellValueChanged
    ) {
      const params = {
        data: props.node.data,
        newValue: jsonString,
        oldValue: props.value,
        column: props.column,
        colDef: props.colDef,
        api: props.api,
        node: props.node,
        type: "cellValueChanged",
        source: "edit",
      };

      // Cancel AG Grid default onCellValueChanged call
      props.api.stopEditing(true);

      // Call your custom onCellValueChanged
      props.colDef.cellEditorParams.onCellValueChanged(params);
    } else {
      // Just cancel editing without changes
      props.api.stopEditing(true);
    }
  };

  useEffect(() => {
    const handleKeyDown = (e) => {
      if (rawMode) {
        return;
      }

      // Enter belongs to the Add form while it is open; closing here would
      // drop the field being added.
      if (e.key === "Enter" && !e.shiftKey && !showAddField) {
        props.api.stopEditing();
      }

      // Add this condition to prevent Tab from closing editor when form is open
      if (e.key === "Tab" && showAddField) {
        e.preventDefault();
        e.stopPropagation();
      }
    };

    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [props?.api, showAddField, rawMode]);

  // Stop Enter keydowns bubbling from the raw JSON editor before they reach
  // AG Grid's native PopupEditorWrapper listener, which otherwise closes the
  // popup and discards unsaved raw edits. Bubble phase lets the editor handle
  // Enter normally to insert a newline.
  useEffect(() => {
    if (!rawMode) return undefined;
    const node = rawEditorRef.current;
    if (!node) return undefined;
    const stopEnterPropagation = (e) => {
      if (e.key === "Enter") {
        e.stopPropagation();
      }
    };
    node.addEventListener("keydown", stopEnterPropagation);
    return () => node.removeEventListener("keydown", stopEnterPropagation);
  }, [rawMode]);

  // Re-clamp the AG Grid popup wrapper inside the viewport on mount and when
  // switching between tree mode and raw JSON mode so Save stays reachable.
  useEffect(() => {
    const popup = rootRef.current?.closest?.(".ag-popup-editor, .ag-popup-child");
    if (!popup) return undefined;
    clampPopupToViewport(popup);
    if (typeof window === "undefined" || !window.requestAnimationFrame) {
      return undefined;
    }
    const id = window.requestAnimationFrame(() => clampPopupToViewport(popup));
    return () => window.cancelAnimationFrame?.(id);
  }, [rawMode]);

  useImperativeHandle(ref, () => ({
    getValue: () => {
      if (!dirtyRef.current && wasOriginallyEmpty) {
        return props.value ?? "";
      }
      if (value === "" && dirtyRef.current) {
        return "";
      }
      return JSON.stringify(value);
    },
    isPopup: () => true,
    isCancelBeforeStart: () => false,
    isCancelAfterEnd: () => false,
  }));

  const handleValueChange = (path, oldValue, newValue) => {
    dirtyRef.current = true;
    const valuePath = toValuePath(path);
    if (valuePath.length === 0) {
      setValue(newValue);
      return;
    }

    setValue((prev) => {
      const newObj = JSON.parse(JSON.stringify(prev));
      let current = newObj;

      for (let i = 0; i < valuePath.length - 1; i++) {
        current = current[valuePath[i]];
      }

      current[valuePath[valuePath.length - 1]] = newValue;
      return newObj;
    });
  };

  const handleInlineAdd = (path) => {
    setAddPath(toValuePath(path));
    setKeyExistsError(false);
    setShowAddField(true);
  };

  const handleAddFieldSubmit = () => {
    const updated = JSON.parse(JSON.stringify(value));
    let target = updated;

    for (let i = 0; i < addPath.length; i++) {
      target = target[addPath[i]];
    }

    if (Array.isArray(target)) {
      let parsedValue;
      try {
        parsedValue = JSON.parse(newValue);
      } catch {
        parsedValue = newValue;
      }
      target.push(parsedValue);
    } else if (typeof target === "object" && target !== null) {
      if (!newKey.trim()) return;
      if (newKey in target) {
        setKeyExistsError(true);
        return;
      }

      let parsedValue;
      try {
        parsedValue = JSON.parse(newValue);
      } catch {
        parsedValue = newValue;
      }

      target[newKey] = parsedValue;
    } else {
      return;
    }

    dirtyRef.current = true;
    setValue(updated);
    setShowAddField(false);
    setNewKey("");
    setNewValue("");
    setKeyExistsError(false);
  };

  // Enter in the Key or Value field adds the field. Handle it while the event
  // travels down, because the grid's popup editor ends editing on Enter
  // before React's bubbling handlers run.
  const handleAddFieldKeyDown = (e) => {
    if (e.key !== "Enter") return;
    e.preventDefault();
    e.stopPropagation();
    handleAddFieldSubmit();
  };

  const handleRemoveElement = (path) => {
    const valuePath = toValuePath(path);
    if (valuePath.length === 0) return;

    dirtyRef.current = true;
    setValue((prev) => {
      const newObj = JSON.parse(JSON.stringify(prev));
      let current = newObj;

      for (let i = 0; i < valuePath.length - 1; i++) {
        current = current[valuePath[i]];
      }

      const keyToDelete = valuePath[valuePath.length - 1];

      if (Array.isArray(current)) {
        current.splice(keyToDelete, 1);
      } else {
        delete current[keyToDelete];
      }

      return newObj;
    });
  };

  const handleRawJsonSave = ({ newValue: nextValue }) => {
    dirtyRef.current = true;
    setValue(nextValue);
    triggerValueChange(nextValue);
  };

  return (
    <div
      ref={rootRef}
      style={{
        width: "100%",
        maxWidth: "min(540px, calc(100vw - 32px))",
        height: "100%",
        padding: "12px",
        overflow: "auto",
        minWidth: "250px",
        boxSizing: "border-box",
        color: theme.palette.text.primary,
        backgroundColor: theme.palette.background.paper,
        border: `2px solid ${theme.palette.primary.main}`,
        display: "flex",
        flexDirection: "column",
      }}
    >
      {showAddField && (
        <div
          style={{
            position: "absolute",
            color: theme.palette.text.primary,
            backgroundColor: theme.palette.background.paper,
            padding: "10px",
            border: `1px solid ${theme.palette.divider}`,
            borderRadius: "4px",
            boxShadow: theme.customShadows?.dropdown,
            zIndex: 1000,
          }}
        >
          <div style={{ marginBottom: "8px" }}>
            <TextField
              label="Key"
              size="small"
              placeholder={isAddingToArray ? "Optional for arrays" : undefined}
              value={newKey}
              onChange={(e) => {
                setNewKey(e.target.value);
                setKeyExistsError(false); // Clear error on typing
              }}
              onKeyDownCapture={handleAddFieldKeyDown}
              error={!isAddingToArray && keyExistsError}
              helperText={
                !isAddingToArray && keyExistsError ? "Key already exists" : ""
              }
            />
          </div>
          <div style={{ marginBottom: "8px" }}>
            <TextField
              label="Value"
              size="small"
              value={newValue}
              onChange={(e) => setNewValue(e.target.value)}
              onKeyDownCapture={handleAddFieldKeyDown}
            />
          </div>
          <div
            style={{ display: "flex", justifyContent: "flex-end", gap: "8px" }}
          >
            <Button
              size="small"
              onClick={() => {
                setShowAddField(false);
                setNewKey("");
                setNewValue("");
                setKeyExistsError(false);
              }}
            >
              Cancel
            </Button>
            <Button
              size="small"
              variant="contained"
              onClick={handleAddFieldSubmit}
            >
              Add
            </Button>
          </div>
        </div>
      )}

      {rawMode ? (
        <div ref={rawEditorRef} data-raw-json-editor="true">
          <EditJson
            params={{ ...props, value: JSON.stringify(value, null, 2) }}
            onClose={() => setRawMode(false)}
            onCellValueChanged={handleRawJsonSave}
          />
        </div>
      ) : (
        <Box
          sx={{
            resize: "both",
            overflow: "auto",
            minHeight: "180px",
            maxHeight: "500px",
            width: "min(412px, calc(100vw - 64px))",
            maxWidth: "100%",
            color: "text.primary",
            scrollbarWidth: "none",
            msOverflowStyle: "none",
            "&::-webkit-scrollbar": {
              display: "none",
            },
            "& input, & textarea": {
              color: "text.primary",
              bgcolor: "background.paper",
            },
          }}
        >
          <JsonViewer
            value={displayValue}
            theme={theme.palette.mode}
            displayDataTypes={false}
            displaySize={false}
            indentWidth={2}
            rootName={false}
            editable={true}
            enableAdd={(path, currentValue) =>
              typeof currentValue === "object" && currentValue !== null
            }
            enableDelete={() => true}
            onDelete={handleRemoveElement}
            onAdd={handleInlineAdd}
            onChange={handleValueChange}
            valueTypes={EDITABLE_JSON_MEDIA_VALUE_TYPES}
            sx={{
              fontSize: "11px",
              color: "text.primary",
              "& .jv-edit-input": {
                border: "1px solid",
                borderColor: "divider",
                borderRadius: "4px",
                padding: "2px 4px",
                color: "text.primary",
                backgroundColor: "background.paper",
              },
            }}
          />
        </Box>
      )}

      <div style={{ marginTop: "12px", textAlign: "right" }}>
        <Stack
          direction="row"
          spacing={2}
          justifyContent="flex-start"
          sx={{ mt: 1.5 }}
        >
          {!rawMode && (
            <Button
              variant="outlined"
              size="small"
              color="primary"
              startIcon={
                <Icon
                  icon="solar:check-linear"
                  style={{
                    width: 14,
                    height: 14,
                    color: "inherit",
                  }}
                />
              }
              onClick={() => triggerValueChange()}
              sx={{
                p: theme.spacing(2),
                whiteSpace: "nowrap",
              }}
            >
              Apply Changes
            </Button>
          )}
          <Button
            variant="outlined"
            size="small"
            color="primary"
            startIcon={
              <Icon
                icon={rawMode ? "solar:checklist-linear" : "solar:code-linear"}
                style={{
                  width: 14,
                  height: 14,
                  color: "inherit",
                }}
              />
            }
            onClick={() => setRawMode((current) => !current)}
            sx={{
              p: theme.spacing(2),
              whiteSpace: "nowrap",
            }}
          >
            {rawMode ? "View JSON Tree" : "Edit Raw JSON"}
          </Button>
        </Stack>
      </div>
    </div>
  );
});

JsonCellEditor.displayName = "JsonCellEditor";

JsonCellEditor.propTypes = {
  value: PropTypes.any,
  api: PropTypes.object,
  stopEditing: PropTypes.func,
  onCellValueChanged: PropTypes.func,
  node: PropTypes.object,
  column: PropTypes.object,
  colDef: PropTypes.object,
  data: PropTypes.object,
};

export default JsonCellEditor;
