import React, { useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";

import Iconify from "src/components/iconify";
import { useWorkspace } from "src/contexts/WorkspaceContext";

import { capsCanOffer, useSandboxSettings } from "../api/queries";
import {
  CheckAgain,
  CheckResult,
  CopyRequest,
  focusRing,
} from "../components/OffActions";
import {
  canUseCustomLimits,
  canUseNetwork,
  ttlOptions,
} from "../lib/createForm";
import { formatDuration, formatExactTime } from "../lib/format";
import { checkFailureCause, offRequestText } from "../lib/offStateCopy";
import {
  createRefusalCopy,
  joinNames,
  refusalRequestText,
} from "../lib/offerCopy";
import {
  DEPLOYMENT_ADMIN,
  DEPLOYMENT_ADMIN_WHO,
  WORKSPACE_ADMIN,
  workspaceAdminWho,
} from "../lib/recipients";
import {
  canOfferTemplates,
  offeredIds,
  refusedItems,
  settingsCanOffer,
  sizeChoices,
  storedCount,
  templateChoices,
  templateFits,
} from "../lib/settingsForm";

const FIELDS = {
  size: { plural: "sizes", label: "label" },
  template: { plural: "templates", label: "name" },
};

// The list and Settings explain a refusal at page level. In the drawer, name
// the missing prerequisite without repeating either page's full banner.
function blockerText(field, copy, options, names) {
  if (!FIELDS[field])
    return copy.body || "This deployment can't create sandboxes right now.";
  const named = joinNames(names);
  if (copy.restricted && named)
    return `${named} ${names.length === 1 ? "is" : "are"} restricted by this deployment.`;
  const offered = named
    ? `This workspace offers ${named}, but ${names.length === 1 ? "it can't" : "they can't"} run here.`
    : `None of this workspace's ${FIELDS[field].plural} can run here.`;
  if (copy.body) return named ? `${offered} ${copy.body}` : copy.body;
  if (
    field === "size" &&
    options.length &&
    options.every((item) => item.refusedBy === "host")
  )
    return "The machines that run sandboxes can't fit the sizes offered here.";
  if (
    field === "template" &&
    options.length &&
    options.every(
      (item) =>
        item.refusedBy === "host" &&
        /image.+not on the container host/i.test(item.reason || ""),
    )
  )
    return "This deployment doesn't have the images needed for the offered templates.";
  return offered;
}

function templateNeedsSize(template) {
  return (
    !template.available &&
    (template.refusedBy === "size" ||
      (!template.refusedBy && template.reason?.startsWith("Needs at least")))
  );
}

function offerStatus(item) {
  if (item.available) return "available";
  return item.refusedBy === "workspace" ? "workspace" : "unavailable";
}

// "Not offered" says nothing about fit. Settings validates templates against
// the offered sizes, so distinguish a one-card fix, a size change, and no fix.
function templateOffers(templates, sizes, offeredTemplates) {
  const selectable = templates.filter(
    (item) => item.selectable ?? canOfferTemplates([item]),
  );
  const offered = sizes.filter((size) => size.available).map(({ id }) => id);
  const unoffered = sizes.filter(
    (size) =>
      !size.available && (size.selectable ?? size.refusedBy === "workspace"),
  );
  const options = new Map();
  let direct = false;
  let sizeFix;
  selectable.forEach((template) => {
    const needsSize = templateNeedsSize(template);
    if (!needsSize && templateFits(template, offered)) {
      options.set(template.id, template.available ? "available" : "workspace");
      direct = true;
      return;
    }
    if (needsSize && !template.minSize) return;
    const size = unoffered.find(({ id }) => templateFits(template, [id]));
    if (!size) return;
    options.set(template.id, "needsSize");
    const needsTemplate = !template.available && !needsSize;
    // Prefer offering just a size over asking for changes to both offers.
    if (!sizeFix || (sizeFix.needsTemplate && !needsTemplate))
      sizeFix = { template, size, needsTemplate };
  });
  // A template that isn't offered can't explain the current refusal. If
  // Settings isn't readable, only a size refusal in caps can confirm this.
  const blockedTemplate =
    !direct && !sizeFix
      ? selectable.find(
          (item) =>
            item.minSize &&
            templateNeedsSize(item) &&
            (offeredTemplates?.includes(item.id) ?? true),
        )
      : null;
  return { options, direct, sizeFix: direct ? null : sizeFix, blockedTemplate };
}

function templateSizeBlocker(template, sizes) {
  if (!template) return null;
  const minimum =
    sizes.find(({ id }) => id === template.minSize)?.label || template.minSize;
  return `${template.name || template.id} needs at least ${minimum}, but no size it fits can run here.`;
}

function templateOffersFromSettings(view) {
  const offered = offeredIds(view, "size");
  const sizes = sizeChoices(view).map((size) => ({
    ...size,
    available: size.available ?? offered.includes(size.id),
  }));
  return templateOffers(
    templateChoices(view),
    sizes,
    offeredIds(view, "template"),
  );
}

function optionGroups(items, key, statusOf = offerStatus) {
  const groups = {
    available: [],
    workspace: [],
    needsSize: [],
    unavailable: [],
  };
  items.forEach((item) => {
    groups[statusOf(item)].push(item[key] || item.id);
  });
  return groups;
}

function optionLines(groups) {
  return [
    groups.available.length > 0 &&
      `${joinNames(groups.available)} can run here.`,
    groups.workspace.length > 0 &&
      `${joinNames(groups.workspace)} can run here if offered in Settings.`,
    groups.needsSize.length > 0 &&
      `${joinNames(groups.needsSize)} can run here after a change in Settings.`,
    groups.unavailable.length > 0 &&
      `${joinNames(groups.unavailable)} can't run here.`,
  ].filter(Boolean);
}

function OptionRow({ label, testId, lines }) {
  return (
    <Box
      component="div"
      data-testid={testId}
      sx={{
        display: "grid",
        gridTemplateColumns: "minmax(0, 1fr) minmax(0, 3fr)",
        gap: 1.25,
        py: 1,
        borderBottom: "1px solid",
        borderColor: "divider",
      }}
    >
      <Typography component="dt" typography="s1" fontWeight={500}>
        {label}
      </Typography>
      <Typography
        component="dd"
        typography="s1"
        color="text.secondary"
        sx={{ m: 0, overflowWrap: "anywhere", textWrap: "pretty" }}
      >
        {lines.map((line) => (
          <Box component="span" display="block" key={line}>
            {line}
          </Box>
        ))}
      </Typography>
    </Box>
  );
}

OptionRow.propTypes = {
  label: PropTypes.string.isRequired,
  testId: PropTypes.string.isRequired,
  lines: PropTypes.arrayOf(PropTypes.string).isRequired,
};

function checkResult(last) {
  if (!last) return null;
  const time = formatExactTime(last.at);
  if (last.failure) {
    const {
      attempt = "Tried the sandbox service",
      cause,
      next: step,
    } = last.failure;
    return {
      title: "Couldn't confirm availability",
      checked: `${attempt} at ${time}.`,
      cause,
      next: step,
    };
  }
  return {
    title: "Creation is still blocked",
    checked: `Checked the sandbox service at ${time}.`,
    cause: last.blocker,
    next: last.next,
  };
}

const requestWorkspace = (name) =>
  name ? `our ${name} workspace` : "our Future AGI workspace";

function workspaceRequest(name, field, candidates, sizeOffer) {
  const workspace = requestWorkspace(name);
  if (sizeOffer) {
    return `Could you open Sandbox settings for ${workspace} and ${sizeOffer}? None of our current templates can run here.`;
  }
  const examples = candidates.length
    ? ` Please consider ${joinNames(candidates)}.`
    : "";
  return `Could you open Sandbox settings for ${workspace} and offer a sandbox ${field} that can run here? Our current ${FIELDS[field].plural} can't run here.${examples}`;
}

/** Describe a refusal using the caps and Settings from the same read. */
function blockedOffer(caps, settings) {
  const refusal = caps.createRefusal;
  const field = refusal.field;
  const hasCard = Boolean(FIELDS[field]);
  // Wait for the first answer. If an earlier read failed, keep the caps-based
  // action and Check again spinner in place while the query retries.
  const checkingSettings =
    hasCard && settings.isPending && !settings.errorUpdatedAt;
  const sizes = caps.sizes ?? [];
  const templates = caps.templates ?? [];
  const settingsView = settings.isSuccess ? settings.data : null;
  const templateOptions =
    field === "template"
      ? settingsView?.operator
        ? templateOffersFromSettings(settingsView)
        : templateOffers(templates, sizes)
      : null;
  const sizeFix = templateOptions?.sizeFix;
  const runnable = templateOptions
    ? templateOptions.direct || Boolean(sizeFix)
    : capsCanOffer(caps, field);
  const canOffer =
    !checkingSettings &&
    (templateOptions || !settingsView
      ? runnable
      : settingsCanOffer(settingsView, field));
  const kept = settings.isSuccess ? refusedItems(settings.data, field) : [];
  const copy = createRefusalCopy(refusal, {
    // The panel introduces the reader's next action separately.
    canEdit: true,
    canOffer,
    kept,
    stored: settings.isSuccess ? storedCount(settings.data, field) : null,
    runnable,
  });
  const sizeBlocker = templateSizeBlocker(
    templateOptions?.blockedTemplate,
    sizes,
  );
  const blocker =
    sizeBlocker ||
    blockerText(field, copy, field === "size" ? sizes : templates, copy.names);
  let sizeOffer = null;
  if (sizeFix) {
    const size = sizeFix.size.label || sizeFix.size.id;
    const template = sizeFix.template.name || sizeFix.template.id;
    sizeOffer = sizeFix.needsTemplate
      ? `offer ${size} and the ${template} template`
      : `offer ${size} so ${template} can run`;
  }
  const settingsStep = `In Sandbox settings, ${sizeOffer || `offer a ${field} that can run here`}.`;
  const inSettings = hasCard && canOffer;
  const recipient = inSettings ? WORKSPACE_ADMIN : DEPLOYMENT_ADMIN;
  return {
    blocker,
    checkingSettings,
    copy,
    inSettings,
    recipient,
    settingsStep,
    sizeBlocker,
    sizeFix,
    templateOptions,
    sizeOffer,
    sizes,
    templates,
  };
}

export default function CreateBlockedPanel({
  caps,
  primary,
  onSection,
  onCheckAgain,
}) {
  const workspace = useWorkspace();
  const workspaceName =
    workspace?.currentWorkspaceDisplayName || workspace?.currentWorkspaceName;
  const [checked, setChecked] = useState(null);
  const field = caps.createRefusal.field;
  const hasCard = Boolean(FIELDS[field]);
  const settings = useSandboxSettings({ enabled: hasCard });
  const {
    blocker,
    checkingSettings,
    copy,
    inSettings,
    recipient,
    settingsStep,
    sizeBlocker,
    sizeFix,
    templateOptions,
    sizeOffer,
    sizes,
    templates,
  } = blockedOffer(caps, settings);
  const canEdit = Boolean(caps.settings?.canEdit);
  const sizeGroups = optionGroups(sizes, FIELDS.size.label);
  const templateGroups = optionGroups(
    templates,
    FIELDS.template.label,
    templateOptions
      ? ({ id }) => templateOptions.options.get(id) ?? "unavailable"
      : offerStatus,
  );
  const sizeLines = optionLines(sizeGroups);
  const templateLines = optionLines(templateGroups);
  if (field !== "size" && canUseCustomLimits(caps))
    sizeLines.push("Custom limits are allowed.");
  if (!sizeLines.length) sizeLines.push("No size can run here.");
  if (!templateLines.length)
    templateLines.push(
      field === "template"
        ? "No template can run here."
        : caps.images.length
          ? "Use an offered image instead."
          : "None offered.",
    );
  const networkDefault = caps.defaultNetwork === "full" ? "on" : "off";
  const network = canUseNetwork(caps)
    ? `Off or on · ${networkDefault} by default`
    : "Off only";
  const timeouts = ttlOptions(caps);
  const from = formatDuration(timeouts[0]);
  const to = formatDuration(timeouts.at(-1));
  const idle =
    timeouts.length > 1
      ? `Options from ${from} to ${to} · ${formatDuration(caps.idleTtlSeconds.default)} by default`
      : `${from} idle`;
  const rows = [
    ["Template", "template", templateLines],
    ["Size", "size", sizeLines],
    ["Network", "network", [network]],
    ["Idle timeout", "timeout", [idle]],
  ];

  const introduction = inSettings
    ? `That's ${workspaceAdminWho(workspaceName)}.`
    : `That's ${DEPLOYMENT_ADMIN_WHO}.`;
  const groups = field === "size" ? sizeGroups : templateGroups;
  const request = inSettings
    ? workspaceRequest(
        workspaceName,
        field,
        [...groups.available, ...groups.workspace],
        sizeOffer,
      )
    : sizeBlocker
      ? `${sizeBlocker} Could you make a compatible size available for ${requestWorkspace(workspaceName)}?`
      : hasCard
        ? refusalRequestText(workspaceName, field, copy)
        : offRequestText(workspaceName, { hasReason: true });

  // The timed result records what the manual read found, not what a later
  // background refresh puts in the blocking panel.
  const check = async () => {
    const complete = (finding) =>
      setChecked({ ...finding, at: new Date(Date.now()).toISOString() });
    const failure = (error, options) =>
      complete({ failure: checkFailureCause(error, options) });
    try {
      const result = await onCheckAgain();
      const after = result?.data?.caps;
      const settingsResult = result?.settingsResult;
      if (result?.cancelled || settingsResult?.cancelled) return result;
      if (result?.isError) failure(result.error);
      else if (settingsResult?.isError)
        failure(settingsResult.error, { inSettings: true });
      else if (
        result?.isSuccess &&
        !result.isFetching &&
        after?.createRefusal &&
        settingsResult?.isSuccess &&
        !settingsResult.isFetching
      ) {
        const found = blockedOffer(after, settingsResult);
        complete({
          blocker: found.blocker,
          next:
            found.inSettings && after.settings?.canEdit
              ? found.settingsStep
              : `Ask ${found.recipient} to review the request.`,
        });
      }
      return result;
    } catch (error) {
      failure(error);
      throw error;
    }
  };

  return (
    <Stack spacing={2.5}>
      <Stack direction="row" alignItems="flex-start" spacing={1}>
        <Iconify
          icon="solar:danger-triangle-linear"
          width={16}
          aria-hidden="true"
          sx={{ color: "warning.main", flexShrink: 0 }}
        />
        <Box>
          <Typography component="h2" typography="m3" color="text.primary">
            Creation is blocked
          </Typography>
          <Typography
            component="p"
            typography="s1"
            color="text.secondary"
            sx={{ mt: 0.5 }}
          >
            {blocker}
          </Typography>
        </Box>
      </Stack>
      <Box>
        <Typography component="h2" typography="m3" color="text.primary">
          Sandbox options
        </Typography>
        <Typography
          component="p"
          typography="s1"
          color="text.secondary"
          sx={{ mt: 0.5 }}
        >
          Read-only while creation is blocked.
        </Typography>
        <Box
          component="dl"
          sx={{ m: 0, mt: 1, borderTop: "1px solid", borderColor: "divider" }}
        >
          {rows.map(([label, key, lines]) => (
            <OptionRow
              key={key}
              label={label}
              testId={`blocked-create-${key}`}
              lines={lines}
            />
          ))}
        </Box>
      </Box>
      {checkingSettings ? (
        <Typography
          role="status"
          component="p"
          typography="s1"
          color="text.secondary"
        >
          Checking Sandbox settings…
        </Typography>
      ) : inSettings && canEdit ? (
        <Stack alignItems={{ xs: "stretch", sm: "flex-start" }} spacing={1}>
          <Typography component="p" typography="s1" color="text.secondary">
            {settingsStep}
          </Typography>
          <Button
            variant={primary ? "contained" : "outlined"}
            size="small"
            onClick={() => onSection(sizeFix ? "sizes" : copy.section)}
            disableRipple
            sx={focusRing}
            data-testid="create-refusal-settings"
          >
            Open sandbox settings
          </Button>
        </Stack>
      ) : (
        <Stack spacing={1}>
          <Typography component="h2" typography="m3" color="text.primary">
            Ask {recipient}
          </Typography>
          <Typography component="p" typography="s1" color="text.secondary">
            {introduction}
            {canEdit &&
              " If that's you, use the request to review what can run here."}
          </Typography>
          <Box
            sx={{
              p: 1.5,
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1,
            }}
          >
            <Typography component="p" typography="s1" fontWeight={600}>
              For: {recipient}
            </Typography>
            <Typography
              component="p"
              typography="s1"
              color="text.secondary"
              data-testid="blocked-create-request"
              sx={{ mt: 0.5, overflowWrap: "anywhere" }}
            >
              {request}
            </Typography>
          </Box>
          <Box
            sx={{
              display: "flex",
              flexDirection: { xs: "column", sm: "row" },
              flexWrap: "wrap",
              gap: 1,
            }}
          >
            <CopyRequest
              request={() => request}
              label={`Copy request for ${recipient}`}
              toast={`Request copied. Paste it to ${recipient}.`}
              contained={primary}
            />
            {canEdit && onCheckAgain && (
              <CheckAgain
                onCheckAgain={check}
                onChecking={() => setChecked(null)}
                onChecked={() => {}}
              />
            )}
          </Box>
        </Stack>
      )}
      <CheckResult result={checkResult(checked)} />
    </Stack>
  );
}

CreateBlockedPanel.propTypes = {
  caps: PropTypes.object.isRequired,
  /** The modal no longer owns the primary action during its exit transition. */
  primary: PropTypes.bool.isRequired,
  onSection: PropTypes.func.isRequired,
  onCheckAgain: PropTypes.func,
};
