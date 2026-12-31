import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Checkbox from "@mui/material/Checkbox";
import FormControlLabel from "@mui/material/FormControlLabel";
import MenuItem from "@mui/material/MenuItem";
import Switch from "@mui/material/Switch";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import LoadingButton from "@mui/lab/LoadingButton";
import { useQueryClient } from "@tanstack/react-query";
import { useSnackbar } from "notistack";
import { useLocation, useMatch } from "react-router-dom";

import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import useReauthNote from "src/sections/omega/shared/reauth/useReauthNote";

import CodeButton from "../../code/CodeButton";
import { sandboxSettingsRequests } from "../../code/sandboxRequests";
import { sandboxKeys, useSandboxSettings } from "../api/queries";
import { useSandboxesApi } from "../api/SandboxesApiContext";
import CreateRefusalBanner from "../components/CreateRefusalBanner";
import SandboxErrorState from "../components/SandboxErrorState";
import SeePlans from "../components/SeePlans";
import SandboxesUnavailable, {
  sandboxesUnavailable,
  useSandboxesUnavailable,
} from "../components/SandboxesUnavailable";
import Section from "../components/Section";
import SessionGate, { LoadingRows } from "../components/SessionGate";
import { sizeSummary, ttlOptions } from "../lib/createForm";
import { formatDuration } from "../lib/format";
import { SANDBOX_SETTINGS_PATH } from "../lib/links";
import { joinNames, sizeReason, templateReason } from "../lib/offerCopy";
import { PLACE_CHANGED, requestPlace } from "../lib/requestPlace";
import { formatSeconds } from "../lib/runOptions";
import { PLAN_ALLOWS_NONE, PLAN_COUNTS } from "../lib/runningLimit";
import { useMayEditSandboxSettings } from "../lib/settingsRole";
import {
  buildSettingsPayload,
  clashText,
  commandLimit,
  defaultTemplateChoices,
  effectiveMaxActiveCeiling,
  formOver,
  hiddenText,
  keptLocked,
  orderSizes,
  reconcileDefaults,
  refusedHidden,
  refusedItems,
  runnableSizes,
  settingsCanOffer,
  settingsFormFrom,
  sizeChoices,
  storedCount,
  templateChoices,
  templateFitNote,
  toggle,
  validateSettings,
} from "../lib/settingsForm";

/** What the settings read has said so far: still loading, sandboxes off, or the form. */
const READ = { LOADING: "loading", OFF: "off", READY: "ready" };

// The off state's subtitle names no host: the cause may be something else.
const SUBTITLE = {
  [READ.OFF]:
    "Sizes, network and limits will appear here once sandboxes are set up.",
  [READ.READY]:
    "What people in this workspace can create, within this deployment's limits.",
};
// Only said when something here can be changed.
const NARROW = "You can narrow them here.";
// The tag on a row this deployment can't run, checked or not.
const CANT_RUN_TAG = "Can't run here";
// Explanations below an empty default field, local to that field.
const DEFAULT_HELP = {
  noSize: "No size can run here",
  sizeFirst: "Offer a size that can run first",
  noTemplate: "No template can run here",
  templateFirst: "Offer a template that can run first",
  noFit: "No compatible template is offered",
};

/**
 * Whether this reader can change anything in the form: they can edit, and
 * some size, template or image can be turned on or off.
 */
function canNarrow(view) {
  if (!view?.canEdit || !view.operator) return false;
  return (
    sizeChoices(view).some((size) => size.selectable) ||
    templateChoices(view).some((template) => template.selectable) ||
    view.operator.images.length > 0
  );
}

/**
 * The one style for every reason line on this page (kept, disabled and
 * nothing-runnable rows alike): the secondary text token, which reads at
 * 4.5:1 or more on the card in both schemes, behind a small warning mark in
 * the status warning token.
 */
const REASON_ICON = "solar:danger-triangle-linear";
function ReasonLine({ children, id, testId }) {
  return (
    <Typography
      typography="s2"
      color="text.secondary"
      id={id}
      data-testid={testId}
      sx={{ display: "flex", alignItems: "flex-start", gap: 0.5 }}
    >
      <Iconify
        icon={REASON_ICON}
        width={13}
        sx={{ color: "status.warning.fg", flexShrink: 0, mt: "1px" }}
      />
      <span>{children}</span>
    </Typography>
  );
}

ReasonLine.propTypes = {
  children: PropTypes.node,
  id: PropTypes.string,
  testId: PropTypes.string,
};

/**
 * A card's own error (what blocks Save), in the page's one alert colour: the
 * status warning token, the same as the reason lines' mark and the banner.
 */
function SectionError({ children, testId }) {
  return (
    <Typography
      typography="s2"
      color="status.warning.fg"
      data-testid={testId}
      sx={{ display: "flex", alignItems: "flex-start", gap: 0.5 }}
    >
      <Iconify
        icon={REASON_ICON}
        width={13}
        sx={{ flexShrink: 0, mt: "1px" }}
      />
      <span>{children}</span>
    </Typography>
  );
}

SectionError.propTypes = {
  children: PropTypes.node,
  testId: PropTypes.string,
};

/**
 * The lines under a card's list (the kept note, then its error), each on its
 * own line with the same gap between them, never on top of each other. No
 * box at all when there is no line.
 */
function CardNotes({ children }) {
  if (!React.Children.toArray(children).some(Boolean)) return null;
  return (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 0.75, mt: 0.75 }}>
      {children}
    </Box>
  );
}

CardNotes.propTypes = { children: PropTypes.node };

/**
 * A field's own error in the page's one alert colour (status.warning.fg, as
 * SectionError and the reason marks): its label, outline and helper text.
 * Set on each part itself, so it wins over MUI's error.main there.
 */
const WARNING_ERROR = { "&.Mui-error": { color: "status.warning.fg" } };
const warningErrorProps = {
  InputLabelProps: { sx: WARNING_ERROR },
  FormHelperTextProps: { sx: WARNING_ERROR },
  InputProps: {
    sx: {
      "&.Mui-error .MuiOutlinedInput-notchedOutline": {
        borderColor: "status.warning.fg",
      },
    },
  },
};

/** A default field holds a value; an empty field explains why below it. */
function DefaultField({
  id,
  label,
  value,
  choices,
  emptyHelp,
  error,
  readOnly,
  onChange,
}) {
  const empty = choices.length === 0;
  return (
    <TextField
      select
      id={id}
      size="small"
      label={label}
      value={choices.some((choice) => choice.id === value) ? value : ""}
      onChange={(event) => onChange(event.target.value)}
      disabled={empty || readOnly}
      error={!empty && Boolean(error)}
      helperText={empty ? emptyHelp : error}
      sx={{ mt: 1.5, width: (theme) => theme.spacing(27.5), maxWidth: "100%" }}
      {...warningErrorProps}
      InputLabelProps={{
        shrink: true,
        sx: {
          ...WARNING_ERROR,
          "&&&&.Mui-disabled": { color: "text.secondary" },
        },
      }}
      FormHelperTextProps={{
        sx: {
          "&, &.Mui-disabled": { color: "text.secondary" },
          ...WARNING_ERROR,
        },
      }}
      SelectProps={{
        sx: {
          "&.Mui-disabled": {
            bgcolor: "action.hover",
            "& .MuiSelect-icon": { display: "none" },
          },
        },
      }}
      inputProps={{ "data-testid": id }}
    >
      {choices.map((choice) => (
        <MenuItem key={choice.id} value={choice.id}>
          {choice.label}
        </MenuItem>
      ))}
    </TextField>
  );
}

DefaultField.propTypes = {
  id: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  choices: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string.isRequired,
      label: PropTypes.string.isRequired,
    }),
  ).isRequired,
  emptyHelp: PropTypes.string.isRequired,
  error: PropTypes.string,
  readOnly: PropTypes.bool,
  onChange: PropTypes.func.isRequired,
};

/** The form's column; the header's title row is as wide. */
const FORM_WIDTH = 760;

/** The cards a link or a refusal can move to: `#sizes`, `#templates`. */
const SECTION_IDS = {
  sizes: "sandbox-settings-sizes",
  templates: "sandbox-settings-templates",
};

/** Scroll to one of this page's cards and put focus on it. */
function focusSection(section) {
  const card = SECTION_IDS[section]
    ? document.getElementById(SECTION_IDS[section])
    : null;
  if (!card) return;
  card.scrollIntoView?.({ block: "start" });
  card.focus({ preventScroll: true });
}

// One title in every state, so the page never changes its name under the
// reader. Code sits in the header's action row, as on the list page, once
// the form is there.
function Header({ read = READ.LOADING, narrow = false }) {
  const subtitle =
    read === READ.READY && narrow
      ? `${SUBTITLE[read]} ${NARROW}`
      : SUBTITLE[read];
  return (
    // The list page's frame (SandboxPageFrame): p 2, then a gap of 2, and
    // the same title row with its actions on the right (below it on a phone),
    // as wide as the form so Code lines up with its right edge.
    <Box
      sx={{
        mb: 2,
        maxWidth: FORM_WIDTH,
        display: "flex",
        alignItems: { xs: "flex-start", sm: "center" },
        justifyContent: "space-between",
        flexDirection: { xs: "column", sm: "row" },
        gap: 1.5,
      }}
    >
      <Box sx={{ minWidth: 0 }}>
        {/* The design system's page title (m1 at 600), as page-header draws it. */}
        <Typography
          component="h1"
          variant="m1"
          fontWeight="fontWeightSemiBold"
          color="text.primary"
        >
          Sandboxes
        </Typography>
        {/* No subtitle while the read is loading, so it never flips under the reader. */}
        {subtitle && (
          <Typography typography="s1" color="text.secondary">
            {subtitle}
          </Typography>
        )}
      </Box>
      {read === READ.READY && (
        <Box sx={{ flexShrink: 0, display: "flex", gap: 1 }}>
          <CodeButton
            requests={sandboxSettingsRequests()}
            subject="sandbox settings"
          />
        </Box>
      )}
    </Box>
  );
}

Header.propTypes = {
  read: PropTypes.oneOf(Object.values(READ)),
  /** Something in the form can be changed: the subtitle says so. */
  narrow: PropTypes.bool,
};

function CheckList({ items, selected, disabled, onToggle, testId }) {
  return (
    <Box
      data-testid={testId}
      sx={{ display: "flex", flexDirection: "column", gap: 0.25 }}
    >
      {items.map((item) => {
        const checked = selected.includes(item.id);
        // Something this deployment can't run is never turned on here. One
        // the workspace already offers (kept) shows as offered and can be
        // removed, unless nothing on the card can run (`keepLocked`): then
        // it stays checked and the note explains that it cannot be unchecked here.
        const dimmed = item.locked && !checked;
        const fixed = item.locked && checked && item.keepLocked;
        const unavailable = disabled || dimmed || fixed;
        return (
          <FormControlLabel
            key={item.id}
            disabled={unavailable}
            control={
              <Checkbox
                size="small"
                checked={checked}
                // Never turned on, even by a click that reaches a disabled box.
                onChange={() => !unavailable && onToggle(item.id)}
                sx={(theme) => ({
                  "&.Mui-disabled": {
                    color: theme.palette.text.disabled,
                  },
                })}
                inputProps={{
                  "data-testid": `${testId}-${item.id}`,
                  "aria-describedby": item.reasonId,
                }}
              />
            }
            label={
              <Box sx={{ display: "flex", flexDirection: "column", py: 0.5 }}>
                <Box
                  sx={{
                    display: "flex",
                    alignItems: "center",
                    flexWrap: "wrap",
                    columnGap: 1,
                  }}
                >
                  <Typography
                    typography="s1"
                    // A size or template this deployment can't run reads as
                    // unavailable, in the secondary colour (readable on both
                    // schemes), whether the workspace still offers it
                    // (checked) or not; its tag says why it is set apart.
                    color={item.locked ? "text.secondary" : "text.primary"}
                  >
                    {item.label}
                  </Typography>
                  {item.locked && (
                    <StatusBadge
                      role="warning"
                      variant="badge"
                      size="sm"
                      dot={false}
                      label={CANT_RUN_TAG}
                      data-testid={`${testId}-${item.id}-tag`}
                    />
                  )}
                </Box>
                {/* What it is stays, whether it can run or not. */}
                {item.description && (
                  <Typography
                    typography="s2"
                    color="text.secondary"
                    data-testid={`${testId}-${item.id}-${item.locked || item.reason ? "description" : "detail"}`}
                  >
                    {item.description}
                  </Typography>
                )}
                {item.reason && (
                  <ReasonLine
                    id={item.reasonId}
                    testId={`${testId}-${item.id}-detail`}
                  >
                    {item.reason}
                  </ReasonLine>
                )}
              </Box>
            }
            sx={(theme) => ({
              alignItems: "flex-start",
              m: 0,
              "& .MuiCheckbox-root": {
                mt: 0.25,
              },
              "& .MuiCheckbox-root.Mui-disabled": {
                color: theme.palette.text.disabled,
              },
              // A checked box that can be changed is in the accent colour in
              // both schemes, its mark in the accent's contrast text.
              "& .MuiCheckbox-root.Mui-checked:not(.Mui-disabled)": {
                color: theme.palette.primary.main,
                "& path[stroke]": {
                  stroke: theme.palette.primary.contrastText,
                },
              },
              // The disabled label colour is the lines' own, set above.
              "& .MuiFormControlLabel-label.Mui-disabled": {
                color: theme.palette.text.primary,
              },
            })}
          />
        );
      })}
    </Box>
  );
}

CheckList.propTypes = {
  items: PropTypes.array.isRequired,
  selected: PropTypes.array.isRequired,
  disabled: PropTypes.bool,
  onToggle: PropTypes.func.isRequired,
  testId: PropTypes.string.isRequired,
};

/** Share identical explanations across unavailable sizes, not across distinct limits. */
function explainSizes(choices, locked, maxLimits) {
  const byReason = new Map();
  const items = choices.map((size) => {
    const reason = size.selectable ? null : sizeReason(size, maxLimits);
    const item = {
      id: size.id,
      label: size.cpus ? `${size.label} · ${sizeSummary(size)}` : size.label,
      name: size.label,
      description: size.goodFor,
      reason,
      reasonId: reason ? `settings-size-${size.id}-reason` : undefined,
      locked: !size.selectable,
      keepLocked: locked,
    };
    if (reason) {
      if (!byReason.has(reason)) byReason.set(reason, []);
      byReason.get(reason).push(item);
    }
    return item;
  });
  const sharedReasons = [];
  for (const [reason, affected] of byReason) {
    if (affected.length < 2) continue;
    const id = `settings-sizes-shared-${affected[0].id}`;
    const names =
      affected.length === items.length
        ? ""
        : `${joinNames(affected.map((item) => item.name))}: `;
    sharedReasons.push({ id, text: `${names}${reason}` });
    for (const item of affected) {
      item.reason = null;
      item.reasonId = id;
    }
  }
  return { items, sharedReasons };
}

/** What the limit of running sandboxes counts, how high it goes and why. */
function MaxActiveHelp({ view }) {
  const {
    maxActiveCeiling: max,
    by,
    clampedByDeployment,
  } = effectiveMaxActiveCeiling(view);
  const counts = "Hibernated sandboxes do not count.";
  if (max === null && by === "plan")
    return (
      <>
        {PLAN_ALLOWS_NONE}
        <SeePlans testId="settings-see-plans" />
      </>
    );
  if (max === null)
    return view.settings?.maxActive === undefined
      ? `${counts} Empty: this workspace sets no limit of its own.`
      : counts;
  if (by === "plan")
    return (
      <>
        {counts} Up to {max}, which is what your plan allows {PLAN_COUNTS}.
        <SeePlans testId="settings-see-plans" />
      </>
    );
  return clampedByDeployment
    ? `${counts} Up to ${max} on this deployment (set by deployment ceiling).`
    : `${counts} Up to ${max} on this deployment.`;
}

MaxActiveHelp.propTypes = { view: PropTypes.object.isRequired };

function SettingsForm({ view, onCheckAgain }) {
  const api = useSandboxesApi();
  const queryClient = useQueryClient();
  const { currentWorkspaceId } = useWorkspace();
  const { enqueueSnackbar } = useSnackbar();
  const { hash } = useLocation();
  const { operator, caps, canEdit } = view;
  const initial = useMemo(() => settingsFormFrom(view), [view]);
  const [form, setForm] = useState(initial);
  const [saving, setSaving] = useState(false);
  const locked = !canEdit || saving;
  const [error, setError] = useState(null);
  const note = useReauthNote(error?.cause, "Press Save to save them.");
  // The cards the admin has changed. A card's own error (what blocks Save)
  // shows once they change that card or anything else; on arrival the
  // banner and the kept note already say what is wrong.
  const [touched, setTouched] = useState({});
  // Settings that were read again go below what was changed here and not saved.
  const readBefore = useRef(initial);
  useEffect(() => {
    const before = readBefore.current;
    if (before === initial) return;
    readBefore.current = initial;
    setForm((current) => formOver(view, before, current));
  }, [initial, view]);
  // Arriving from a refusal elsewhere (`#sizes`, `#templates`): land on that card.
  useEffect(() => {
    focusSection(hash.replace(/^#/, ""));
  }, [hash]);

  const errors = validateSettings(form, view);
  const invalid = Object.keys(errors).length > 0;
  const limit = commandLimit(view);
  const { maxActiveCeiling } = effectiveMaxActiveCeiling(view);
  const payload = buildSettingsPayload(form, view);
  const dirty =
    JSON.stringify(payload) !==
    JSON.stringify(buildSettingsPayload(initial, view));
  const shown = (card) => touched[card] || dirty;
  const set = (patch) => setForm((current) => ({ ...current, ...patch }));
  // A size or template change keeps both defaults among what is offered.
  const choose = (patch) =>
    setForm((current) => reconcileDefaults({ ...current, ...patch }, view));

  // Templates fit, and defaults come from, the sizes this deployment can run.
  const runSizes = runnableSizes(form.sizes, view);
  const sizeOffers = sizeChoices(view);
  const sizesLocked = keptLocked(view, "size");
  const { items: sizeItems, sharedReasons } = explainSizes(
    sizeOffers,
    sizesLocked,
    view?.caps?.limits?.max,
  );
  const templates = templateChoices(view);
  const templatesLocked = keptLocked(view, "template");
  const templateItems = templates.map((template) => {
    const fitNote =
      template.selectable && form.templates.includes(template.id)
        ? templateFitNote(view, template, runSizes)
        : null;
    return {
      id: template.id,
      label: template.name,
      name: template.name,
      description: template.description,
      reason: template.selectable ? fitNote : templateReason(template),
      locked: !template.selectable,
      keepLocked: templatesLocked,
    };
  });
  // Explain the kept state and only offer a change this reader can make.
  // If the card is locked, the banner explains who can fix the deployment.
  const keptNote = (items, selected, locked, testId) => {
    const kept = items.filter(
      (item) => item.locked && selected.includes(item.id),
    );
    if (kept.length === 0) return null;
    const one = kept.length === 1;
    const subject = one ? `${kept[0].name} is` : "Checked items are";
    let step = "";
    if (locked)
      step = ` ${one ? "It can't" : "They can't"} be unchecked in these settings.`;
    else if (canEdit)
      step = ` Uncheck ${one ? "it" : "them"}, or offer one that can.`;
    return (
      <Typography typography="s2" color="text.secondary" data-testid={testId}>
        {`${subject} in this workspace's offer but can't run here.${step}`}
      </Typography>
    );
  };
  const defaultSizes = sizeOffers.filter(
    (size) => size.selectable && form.sizes.includes(size.id),
  );
  const defaultTemplates = defaultTemplateChoices(
    templates,
    form.templates,
    runSizes,
  );
  const offersTemplate = templates.some(
    (template) => template.selectable && form.templates.includes(template.id),
  );
  let templateHelp = DEFAULT_HELP.templateFirst;
  if (templatesLocked) templateHelp = DEFAULT_HELP.noTemplate;
  else if (offersTemplate) templateHelp = DEFAULT_HELP.noFit;

  const save = async (without = []) => {
    setSaving(true);
    setError(null);
    const place = requestPlace();
    let sent = {};
    try {
      // The page may have been open for long, and a save replaces everything.
      const now = await api.settings();
      if (requestPlace() !== place) throw new Error(PLACE_CHANGED);
      const off = sandboxesUnavailable({ data: now });
      if (off)
        throw new Error(
          `${off.reason || "Sandboxes are off on this deployment now."} Nothing was saved.`,
        );
      const next = formOver(now, initial, form);
      const clash = clashText(next, now, initial, form);
      if (clash)
        throw new Error(
          `These settings have changed since you opened the page, and ${clash}. Nothing was saved. Load the page again to see them.`,
        );
      sent = buildSettingsPayload(next, now, { without });
      await api.saveSettings(sent);
      await queryClient.invalidateQueries({
        queryKey: sandboxKeys.all(currentWorkspaceId ?? "none"),
      });
      setTouched({});
      enqueueSnackbar("Sandbox settings saved", { variant: "success" });
    } catch (failure) {
      setError({
        message: failure.message || "The settings could not be saved.",
        hidden: [...without, ...refusedHidden(failure, sent)],
        cause: failure,
      });
    } finally {
      setSaving(false);
    }
  };

  const idleChoices = caps ? ttlOptions(caps) : [form.idleTtlSeconds];

  return (
    <Box
      data-testid="sandbox-settings"
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 2,
        maxWidth: FORM_WIDTH,
      }}
    >
      {!canEdit && (
        <Alert severity="info" data-testid="sandbox-settings-readonly">
          Only workspace owners and admins can change these settings.
        </Alert>
      )}
      {caps?.createRefusal && (
        <CreateRefusalBanner
          refusal={caps.createRefusal}
          canEdit={Boolean(canEdit)}
          canOffer={settingsCanOffer(view, caps.createRefusal.field)}
          kept={refusedItems(view, caps.createRefusal.field)}
          stored={storedCount(view, caps.createRefusal.field)}
          inSettings
          onSection={focusSection}
          onCheckAgain={onCheckAgain}
          testId="sandbox-settings-refusal"
          actionTestId="sandbox-settings-refusal-action"
        />
      )}

      <Section
        title="Sizes"
        caption="The sizes people can pick when they create a sandbox. A sandbox gets the size it asks for, never more."
        testId="settings-sizes"
        id={SECTION_IDS.sizes}
      >
        <CheckList
          items={sizeItems}
          selected={form.sizes}
          disabled={locked}
          onToggle={(id) => {
            setTouched((current) => ({ ...current, sizes: true }));
            choose({ sizes: orderSizes(toggle(form.sizes, id)) });
          }}
          testId="settings-size"
        />
        <CardNotes>
          {sharedReasons.map(({ id, text }) => (
            <ReasonLine key={id} id={id} testId={id}>
              {text}
            </ReasonLine>
          ))}
          {keptNote(sizeItems, form.sizes, sizesLocked, "settings-sizes-kept")}
          {errors.sizes && shown("sizes") && (
            <SectionError testId="settings-sizes-error">
              {errors.sizes}
            </SectionError>
          )}
        </CardNotes>
        <DefaultField
          id="settings-default-size"
          label="Default size"
          value={form.defaultSize}
          choices={defaultSizes}
          emptyHelp={sizesLocked ? DEFAULT_HELP.noSize : DEFAULT_HELP.sizeFirst}
          error={errors.defaultSize}
          readOnly={locked}
          onChange={(defaultSize) => set({ defaultSize })}
        />
      </Section>

      {templateItems.length > 0 && (
        <Section
          title="Templates"
          caption="Ready images with tools installed. Each one is pinned to an exact image."
          testId="settings-templates"
          id={SECTION_IDS.templates}
        >
          <CheckList
            items={templateItems}
            selected={form.templates}
            disabled={locked}
            onToggle={(id) => {
              setTouched((current) => ({ ...current, templates: true }));
              choose({
                templates: toggle(
                  form.templates,
                  id,
                  templateItems.map((item) => item.id),
                ),
              });
            }}
            testId="settings-template"
          />
          <CardNotes>
            {keptNote(
              templateItems,
              form.templates,
              templatesLocked,
              "settings-templates-kept",
            )}
            {errors.templates && shown("templates") && (
              <SectionError testId="settings-templates-error">
                {errors.templates}
              </SectionError>
            )}
          </CardNotes>
          <DefaultField
            id="settings-default-template"
            label="Default template"
            value={form.defaultTemplate}
            choices={defaultTemplates.map(({ id, name }) => ({
              id,
              label: name,
            }))}
            emptyHelp={templateHelp}
            error={errors.defaultTemplate}
            readOnly={locked}
            onChange={(defaultTemplate) => set({ defaultTemplate })}
          />
        </Section>
      )}

      {operator.images.length > 0 && (
        <Section
          title="Other images"
          caption="Images this deployment allows outside the template catalog."
          testId="settings-images"
        >
          <CheckList
            items={operator.images.map((image) => ({
              id: image,
              label: image,
            }))}
            selected={form.images}
            disabled={locked}
            onToggle={(id) => set({ images: toggle(form.images, id) })}
            testId="settings-image"
          />
        </Section>
      )}

      <Section title="Network" testId="settings-network">
        <Box
          sx={{
            display: "flex",
            alignItems: "flex-start",
            justifyContent: "space-between",
            gap: 2,
          }}
        >
          <Box>
            <Typography typography="s1" color="text.primary">
              Allow sandboxes with outbound network
            </Typography>
            <Typography typography="s2" color="text.secondary">
              {operator.allowNetwork
                ? "Network is off by default. With this on, people can start a sandbox that reaches all public addresses, or only the ones they list, as far as this deployment allows it."
                : "This deployment offers sandboxes without a network only."}
            </Typography>
          </Box>
          <Switch
            checked={form.allowNetwork}
            disabled={locked || !operator.allowNetwork}
            onChange={(event) => set({ allowNetwork: event.target.checked })}
            inputProps={{
              "aria-label": "Allow sandboxes with outbound network",
              "data-testid": "settings-allow-network",
            }}
          />
        </Box>
      </Section>

      <Section title="Limits" testId="settings-limits">
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: { xs: "1fr", sm: "1fr 1fr" },
            gap: 2,
          }}
        >
          <TextField
            size="small"
            type="number"
            label="Running sandboxes limit"
            value={form.maxActive}
            onChange={(event) => set({ maxActive: event.target.value })}
            disabled={locked}
            error={Boolean(errors.maxActive)}
            {...warningErrorProps}
            helperText={errors.maxActive || <MaxActiveHelp view={view} />}
            inputProps={{
              min: 1,
              max: maxActiveCeiling ?? undefined,
              "data-testid": "settings-max-active",
            }}
          />
          <TextField
            select
            size="small"
            label="Default idle timeout"
            value={form.idleTtlSeconds}
            onChange={(event) =>
              set({ idleTtlSeconds: Number(event.target.value) })
            }
            disabled={locked}
            helperText="People can still pick another when they create one."
            inputProps={{ "data-testid": "settings-idle" }}
          >
            {[...new Set([...idleChoices, form.idleTtlSeconds])]
              .sort((a, b) => a - b)
              .map((seconds) => (
                <MenuItem key={seconds} value={seconds}>
                  {formatDuration(seconds)} idle
                </MenuItem>
              ))}
          </TextField>
        </Box>
        {limit && (
          <Typography
            typography="s2"
            color="text.secondary"
            data-testid="settings-command-limit"
            sx={{ pt: 1.5 }}
          >
            Commands may run up to {formatSeconds(limit.seconds)}.{" "}
            {limit.stored > limit.seconds
              ? `The ${formatSeconds(limit.stored)} set through the API is more than this deployment allows now${canEdit ? "; saving this page lowers it" : ""}.`
              : `This was set through the API${canEdit ? "; saving this page keeps it" : ""}.`}
          </Typography>
        )}
      </Section>

      {error && (
        <Alert
          severity="error"
          data-testid="sandbox-settings-error"
          action={
            note?.action ??
            (error.hidden?.length > 0 && (
              <Button
                size="small"
                color="inherit"
                disabled={saving || invalid}
                onClick={() => save(error.hidden)}
                data-testid="sandbox-settings-save-without"
              >
                Save without {error.hidden.length === 1 ? "it" : "them"}
              </Button>
            ))
          }
        >
          {note?.text ?? error.message}
          {error.hidden?.length > 0 && ` ${hiddenText(error.hidden)}`}
        </Alert>
      )}
      {canEdit && (
        <Box sx={{ display: "flex", justifyContent: "flex-end", gap: 1 }}>
          <Button
            color="inherit"
            disabled={!dirty || saving}
            onClick={() => {
              setForm(initial);
              setTouched({});
              setError(null);
            }}
          >
            Reset
          </Button>
          <LoadingButton
            variant="contained"
            color="primary"
            loading={saving}
            disabled={!dirty || invalid}
            onClick={() => save()}
            data-testid="sandbox-settings-save"
          >
            Save
          </LoadingButton>
        </Box>
      )}
      {view.updatedAt && (
        <Typography typography="s3" color="text.secondary">
          Last changed {new Date(view.updatedAt).toLocaleString()}
        </Typography>
      )}
    </Box>
  );
}

SettingsForm.propTypes = {
  view: PropTypes.object.isRequired,
  /** Reads the settings again (the refusal's Check again). */
  onCheckAgain: PropTypes.func,
};

function SettingsBody({ onRead }) {
  const query = useSandboxSettings();
  const byRole = useMayEditSandboxSettings();
  // Nothing here can be set until sandboxes are set up on this deployment. The
  // off answer holds while the settings are read again (an older EE's 503
  // leaves no data, so a refetch looks like a first load), and wins over it.
  const unavailable = useSandboxesUnavailable(query);
  // No data and no error yet is still loading, even when the read is paused
  // offline (isLoading is false then), so the form never gets an empty view.
  const pending = !query.data && !query.error;
  const read = unavailable ? READ.OFF : pending ? READ.LOADING : READ.READY;
  const narrow = read === READ.READY && canNarrow(query.data);
  useEffect(() => {
    onRead(read, narrow);
    return () => onRead(READ.LOADING, false);
  }, [read, narrow, onRead]);
  if (unavailable)
    return (
      <SandboxesUnavailable
        reason={unavailable.reason}
        cause={unavailable.cause}
        // With no data to say (a 503), the reader's Future AGI role decides,
        // the same roles the route's RoleProtection admits. On a 200
        // deployment-off response, EE's unavailableSandboxCaps sets
        // canEdit=false unconditionally; respect Owner/Admin role so Owners are
        // never told to ask their workspace admin.
        canEdit={
          unavailable.fromError
            ? unavailable.canEdit ?? byRole
            : Boolean(unavailable.canEdit || byRole)
        }
        fromError={unavailable.fromError}
        onCheckAgain={() => query.refetch({ throwOnError: true })}
      />
    );
  if (pending) return <LoadingRows />;
  if (query.error && !query.data) {
    return (
      <SandboxErrorState error={query.error} onRetry={() => query.refetch()} />
    );
  }
  return (
    <SettingsForm
      view={query.data}
      onCheckAgain={() => query.refetch({ throwOnError: true })}
    />
  );
}

SettingsBody.propTypes = { onRead: PropTypes.func.isRequired };

/** Settings → Sandboxes: a workspace's own narrowing of the operator's sandbox policy. */
export default function SandboxSettingsPage() {
  const [header, setHeader] = useState({ read: READ.LOADING, narrow: false });
  const onRead = useCallback((read, narrow) => setHeader({ read, narrow }), []);
  const insideSettings = Boolean(useMatch(SANDBOX_SETTINGS_PATH));
  return (
    // SettingsLayout already contributes the list frame's phone inset.
    // Keep our own inset on wider screens and when the page stands alone.
    <Box
      sx={(theme) => ({
        p: 2,
        ...(insideSettings && {
          px: 0,
          [theme.breakpoints.up("sm")]: { px: 2 },
        }),
      })}
    >
      <Header read={header.read} narrow={header.narrow} />
      <SessionGate>
        <SettingsBody onRead={onRead} />
      </SessionGate>
    </Box>
  );
}
