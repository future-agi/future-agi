import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Button,
  ButtonBase,
  IconButton,
  InputBase,
  Stack,
  Typography,
} from "@mui/material";
import { useController, useFormContext } from "react-hook-form";
import Iconify from "src/components/iconify";
import { refusalText } from "../evals/refusalText";
import { ACTORS_COPY } from "./actors.constants";
import { ACTOR_FORM_SHAPE } from "./actors.shapes";
import { lines } from "./actorUtils";
import { Hint, Problems, SectionLabel, TokenPanel } from "./ActorSentence";

const F = ACTORS_COPY.worldActors.form;
const recordLabel = (one) => `${one.store}.${one.collection}`;

/** One thing they know: a fact, a file, or records they can look up. */
function KnowChip({ tag, label, onRemove, danger }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={0.75}
      sx={{
        height: 26,
        pl: 1,
        pr: 0.25,
        maxWidth: "100%",
        border: "1px solid",
        borderColor: danger ? "error.main" : "divider",
        borderRadius: 0.5,
        typography: "s2",
      }}
    >
      <Box component="span" sx={{ typography: "s3", color: "text.secondary" }}>
        {tag}
      </Box>
      <Box
        component="span"
        sx={{
          overflow: "hidden",
          textOverflow: "ellipsis",
          whiteSpace: "nowrap",
        }}
      >
        {label}
      </Box>
      <IconButton
        size="small"
        aria-label={F.removeKnown(label)}
        onClick={onRemove}
        sx={{ p: 0.25 }}
      >
        <Iconify icon="solar:close-linear" width={11} />
      </IconButton>
    </Stack>
  );
}
KnowChip.propTypes = {
  tag: PropTypes.string,
  label: PropTypes.string,
  onRemove: PropTypes.func,
  danger: PropTypes.bool,
};

function AddButton({ icon = "solar:add-circle-linear", children, ...rest }) {
  return (
    <Button
      variant="outlined"
      size="small"
      startIcon={<Iconify icon={icon} width={13} />}
      sx={{ color: "text.secondary" }}
      {...rest}
    >
      {children}
    </Button>
  );
}
AddButton.propTypes = { icon: PropTypes.string, children: PropTypes.node };

/** A row of the files and records panel: picked or not, or locked with why. */
function SourceRow({ label, on, disabled, note, onClick }) {
  return (
    <ButtonBase
      role="option"
      aria-selected={on}
      aria-disabled={disabled || undefined}
      disabled={disabled}
      onClick={onClick}
      sx={{
        width: "100%",
        justifyContent: "space-between",
        textAlign: "left",
        gap: 1.5,
        px: 1.25,
        py: 0.75,
        borderRadius: 0.75,
        "&:hover": { bgcolor: "action.hover" },
        "&.Mui-disabled": { opacity: 0.5 },
      }}
    >
      <Box sx={{ minWidth: 0 }}>
        <Typography
          sx={{
            typography: "s2",
            fontWeight: on ? 500 : 400,
            wordBreak: "break-word",
          }}
        >
          {label}
        </Typography>
        {note && (
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            {note}
          </Typography>
        )}
      </Box>
      {on && <Iconify icon="solar:check-read-linear" width={14} />}
    </ButtonBase>
  );
}
SourceRow.propTypes = {
  label: PropTypes.string,
  on: PropTypes.bool,
  disabled: PropTypes.bool,
  note: PropTypes.string,
  onClick: PropTypes.func,
};

// What they know: facts typed here, the environment's documents, record collections they can look up, and a
// document uploaded for them.
export default function ActorKnowledgeFields({
  form,
  sources,
  upload,
  uploading = false,
  uploadFailure = null,
  uploadRules,
}) {
  const { getValues } = useFormContext();
  const { field: filesField } = useController({ name: "files" });
  const { field: recordsField } = useController({ name: "records" });
  const files = filesField.value;
  const records = recordsField.value;
  const facts = lines(form.value("facts"));
  const [factDraft, setFactDraft] = useState(null);
  const [anchor, setAnchor] = useState(null);
  const uploadError = uploadFailure
    ? refusalText(uploadFailure, F.uploadFailed)
    : "";
  // Evaluator-only files are listed, locked, so it's clear why an actor can't be given them.
  const evaluatorOnly = Object.entries(sources.roles ?? {})
    .filter(([, role]) => role === "evaluator_only")
    .map(([path]) => path);
  const hasRecord = (one) =>
    records.some((held) => recordLabel(held) === recordLabel(one));
  const toggleFile = (path) =>
    form.put(
      "files",
      files.includes(path)
        ? files.filter((one) => one !== path)
        : [...files, path],
    );
  const toggleRecord = (one) =>
    form.put(
      "records",
      hasRecord(one)
        ? records.filter((held) => recordLabel(held) !== recordLabel(one))
        : [...records, one],
    );
  const addFact = () => {
    if (factDraft?.trim())
      form.put("facts", [...facts, factDraft.trim()].join("\n"));
    setFactDraft(null);
  };
  const addUpload = async (file) => {
    try {
      const path = await upload(file);
      // Files may have been added or removed while it uploaded.
      form.put("files", [...new Set([...getValues("files"), path])]);
    } catch {
      // `uploadFailure` says why.
    }
  };
  const nothing = facts.length + files.length + records.length === 0;
  const offered =
    sources.files.length + evaluatorOnly.length + sources.records.length;
  return (
    <div>
      <SectionLabel>{F.whatTheyKnow}</SectionLabel>
      <Stack direction="row" sx={{ flexWrap: "wrap", gap: 0.75 }}>
        {facts.map((fact, index) => (
          <KnowChip
            key={`fact-${index}-${fact}`}
            tag={F.factTag}
            label={fact}
            onRemove={() =>
              form.put(
                "facts",
                facts.filter((_, at) => at !== index).join("\n"),
              )
            }
          />
        ))}
        {files.map((path) => (
          <KnowChip
            key={`file-${path}`}
            tag={F.fileTag}
            label={path}
            onRemove={() => toggleFile(path)}
          />
        ))}
        {records.map((one) => (
          <KnowChip
            key={`rec-${recordLabel(one)}`}
            tag={F.recordsTag}
            label={recordLabel(one)}
            onRemove={() => toggleRecord(one)}
          />
        ))}
        {factDraft !== null && (
          <InputBase
            autoFocus
            value={factDraft}
            placeholder={F.factPlaceholder}
            onChange={(event) => setFactDraft(event.target.value)}
            onBlur={addFact}
            onKeyDown={(event) => {
              if (event.key === "Enter") {
                event.preventDefault();
                addFact();
              }
              if (event.key === "Escape") {
                event.stopPropagation();
                setFactDraft(null);
              }
            }}
            inputProps={{ "aria-label": F.newFact }}
            sx={{
              typography: "s2",
              height: 26,
              px: 1,
              flex: "1 1 280px",
              border: "1px solid",
              borderColor: "text.secondary",
              borderRadius: 0.5,
            }}
          />
        )}
        {nothing && factDraft === null && (
          <Typography
            sx={{
              typography: "s2",
              color: "text.secondary",
              lineHeight: "23px",
            }}
          >
            {F.knowsNothing}
          </Typography>
        )}
      </Stack>
      <Stack
        direction="row"
        sx={{ flexWrap: "wrap", gap: 1, mt: 0.75 }}
      >
        <AddButton onClick={() => setFactDraft("")}>{F.addFact}</AddButton>
        <AddButton
          onClick={(event) => setAnchor(event.currentTarget)}
          aria-haspopup="listbox"
        >
          {F.addSources}
        </AddButton>
        {upload && (
          <AddButton
            icon="solar:cloud-upload-linear"
            component="label"
            disabled={uploading}
          >
            {uploading ? F.uploading : F.upload}
            <input
              hidden
              type="file"
              accept={uploadRules.formats.join(",")}
              onChange={(event) => {
                const file = event.target.files?.[0];
                event.target.value = "";
                if (file) addUpload(file);
              }}
            />
          </AddButton>
        )}
      </Stack>
      {(upload || uploadError) && (
        <Hint error={Boolean(uploadError)}>
          {uploadError ||
            F.uploadHelp(uploadRules.formats, uploadRules.max_label)}
        </Hint>
      )}
      <Problems form={form} names={["facts", "files", "records"]} />
      <TokenPanel
        anchor={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        title={F.sourcesTitle}
        width={340}
        note={offered ? F.filesHelp : null}
      >
        {offered === 0 ? (
          <Typography
            sx={{ typography: "s3", color: "text.secondary", px: 1.25, pb: 1 }}
          >
            {F.noSources}
          </Typography>
        ) : (
          <Stack
            role="listbox"
            aria-label={F.sourcesTitle}
            aria-multiselectable
          >
            {sources.files.map((path) => (
              <SourceRow
                key={`f-${path}`}
                label={path}
                on={files.includes(path)}
                onClick={() => toggleFile(path)}
              />
            ))}
            {evaluatorOnly.map((path) => (
              <SourceRow
                key={`e-${path}`}
                label={path}
                note={F.evaluatorOnly}
                disabled
              />
            ))}
            {sources.records.map((one) => (
              <SourceRow
                key={`r-${recordLabel(one)}`}
                label={recordLabel(one)}
                note={F.recordsHelp}
                on={hasRecord(one)}
                onClick={() => toggleRecord(one)}
              />
            ))}
          </Stack>
        )}
      </TokenPanel>
    </div>
  );
}

ActorKnowledgeFields.propTypes = {
  form: ACTOR_FORM_SHAPE.isRequired,
  sources: PropTypes.shape({
    files: PropTypes.arrayOf(PropTypes.string).isRequired,
    // Every attached file's role by path; evaluator-only files are never in `files`.
    roles: PropTypes.objectOf(PropTypes.string),
    records: PropTypes.arrayOf(
      PropTypes.shape({
        store: PropTypes.string,
        collection: PropTypes.string,
      }),
    ).isRequired,
  }).isRequired,
  // Resolves to the stored path; absent when the environment is locked.
  upload: PropTypes.func,
  uploading: PropTypes.bool,
  uploadFailure: PropTypes.object,
  uploadRules: PropTypes.shape({
    formats: PropTypes.arrayOf(PropTypes.string).isRequired,
    max_label: PropTypes.string.isRequired,
  }).isRequired,
};
