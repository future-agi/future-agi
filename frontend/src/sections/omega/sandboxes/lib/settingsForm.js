/**
 * Settings → Sandboxes, as pure functions of `GET /workspace/sandboxes/settings`
 * ({ settings, operator, caps, canEdit }). A workspace can only narrow what the
 * operator offers, and only among what this deployment can actually run:
 *
 * - a size is a CHOICE when the binding and the host can run it (its caps offer
 *   is available, or refused only by this workspace's own list). A size the
 *   deployment's limit or the host refuses cannot be turned on: it shows
 *   disabled with its reason.
 * - a template is a choice when its image is on the host and the operator
 *   offers it. When a runnable size is offered, the default template must
 *   fit at least one of those sizes. When none is offered, sizes have their
 *   own blocker; the workspace can still choose its template default.
 * - KEPT: a size or template this workspace's stored list offers that this
 *   deployment can't run. It shows as offered (checked) with its reason, as
 *   the refusal that names the stored list says. An admin can remove it; once
 *   removed it can't be offered again. It never counts as something that can
 *   run: it is never a default, never makes a template fit, and never meets
 *   "offer at least one". A save sends it back while it is still checked, so
 *   saving another setting never drops it silently (EE stored this list, so
 *   it takes it back).
 *
 * Saving sends a list (sizes, templates, images) only when it is narrower than
 * every choice, or names or drops a kept item; leaving every choice on keeps
 * the workspace following the operator when more becomes runnable later.
 */
import { sizeReason, templateReason } from "./offerCopy";
import { highestSettingOf } from "./runningLimit";

const SIZE_ORDER = ["small", "medium", "large", "xl"];
const rank = (id) => SIZE_ORDER.indexOf(id);

/** The operator's sizes as caps report them, each marked `selectable`. */
export function sizeChoices(view) {
  const { operator, caps } = view;
  if (!Array.isArray(caps?.sizes)) {
    return operator.sizes.map((id) => ({ id, label: id, selectable: true }));
  }
  return caps.sizes
    .filter((size) => operator.sizes.includes(size.id))
    .map((size) => ({
      ...size,
      selectable: size.available || size.refusedBy === "workspace",
    }));
}

/** Why a template is not offered; `refusedBy` from EE, else read from an older EE's reason. */
function templateRefusal(template) {
  if (template.available) return null;
  if (template.refusedBy) return template.refusedBy;
  if (template.reason?.startsWith("Not offered in this workspace"))
    return "workspace";
  if (template.reason?.startsWith("Needs at least")) return "size";
  if (template.reason?.startsWith("Not offered on this deployment"))
    return "operator";
  return "host";
}

/** The operator's templates as caps report them, each marked `selectable`. */
export function templateChoices(view) {
  const { operator, caps } = view;
  return (caps?.templates || [])
    .filter((template) => operator.templates.includes(template.id))
    .map((template) => {
      const refusedBy = templateRefusal(template);
      return {
        ...template,
        selectable:
          refusedBy === null ||
          refusedBy === "workspace" ||
          refusedBy === "size",
      };
    });
}

/**
 * Whether one of `templates` is one an admin can turn on: on, or off only for
 * this workspace or for want of a size. Pass the operator-filtered choices
 * (`templateChoices`), as `settingsOffersTemplates` does; caps.templates alone
 * also lists templates the operator does not offer, which Settings never shows.
 */
export function canOfferTemplates(templates) {
  return (templates || []).some((template) => {
    const refusedBy = templateRefusal(template);
    return (
      refusedBy === null || refusedBy === "workspace" || refusedBy === "size"
    );
  });
}

/**
 * Whether Sandbox settings shows a Templates card with a template an admin can
 * turn on, from the settings read (`GET /workspace/sandboxes/settings`) that
 * Settings renders. The list, the drawer and Settings all ask this of the same
 * read, so a refusal links to `#templates` only where that card has something
 * to do. No view yet (still loading, or the read failed): false.
 */
export function settingsOffersTemplates(view) {
  if (!view?.operator) return false;
  return canOfferTemplates(templateChoices(view));
}

/** Whether one of `sizes` is at least the template's minimum size. */
export function templateFits(template, sizes) {
  if (!template?.minSize) return sizes.length > 0;
  return sizes.some((id) => rank(id) >= rank(template.minSize));
}

/** Offered templates eligible to be the default, in the order they appear on the card. */
export function defaultTemplateChoices(templates, offered, runSizes) {
  return templates.filter(
    (template) =>
      template.selectable &&
      offered.includes(template.id) &&
      (runSizes.length === 0 || templateFits(template, runSizes)),
  );
}

const ids = (choices) =>
  choices.filter((choice) => choice.selectable).map((choice) => choice.id);

const FIELDS = {
  size: { key: "sizes", choices: sizeChoices },
  template: { key: "templates", choices: templateChoices },
};

/**
 * The one answer to "what does this workspace offer" for `field` ("size" or
 * "template"): the ids its Settings card shows checked when it is read. The
 * form starts from it, and the refusal names its kept items (refusedItems)
 * from it, so the banner never names an item the card shows unchecked.
 *
 * - A stored list: the items of it the card lists, runnable or not (a stored
 *   one that can't run is KEPT: checked, with its reason).
 * - Nothing stored: the workspace follows the operator, and what it can
 *   offer here is what the operator offers that can run. None of that is
 *   kept, so a refusal names none of it.
 */
export function offeredIds(view, field) {
  const { key, choices: of } = FIELDS[field];
  const choices = of(view);
  const listed = choices.map((choice) => choice.id);
  const stored = view.settings?.[key];
  if (Array.isArray(stored)) return stored.filter((id) => listed.includes(id));
  const runnable = ids(choices);
  return view.operator[key].filter((id) => runnable.includes(id));
}

/** Of what the workspace offers for `field`, the ids this deployment can't run. */
const keptOf = (view, field) => {
  const runnable = ids(FIELDS[field].choices(view));
  return offeredIds(view, field).filter((id) => !runnable.includes(id));
};

/** Sizes this workspace offers (checked on the card) that this deployment can't run. */
export function keptSizes(view) {
  return keptOf(view, "size");
}

/** Templates this workspace offers (checked on the card) that this deployment can't run. */
export function keptTemplates(view) {
  return keptOf(view, "template");
}

/**
 * Whether the kept items of `field` stay as they are: nothing on that card
 * can run here, so unchecking one could never be saved (no list is sent then)
 * and offering another isn't possible either. Only the person who runs the
 * deployment can change what it can run. The card shows them checked and
 * locked so the workspace offer does not change silently.
 */
export function keptLocked(view, field) {
  if (!view?.operator || !FIELDS[field]) return false;
  return ids(FIELDS[field].choices(view)).length === 0;
}

/**
 * What a size or template refusal (`field` "size" or "template") can name:
 * the items the Settings card shows checked that this deployment can't run,
 * each with the card's own reason (`{ id, label, reason }`). Only items the
 * card lists count, so the refusal never names one it doesn't show checked.
 * No view yet, or another field: empty.
 */
export function refusedItems(view, field) {
  if (!view?.operator || !FIELDS[field]) return [];
  const choices = FIELDS[field].choices(view);
  return keptOf(view, field).map((id) => {
    const item = choices.find((choice) => choice.id === id);
    return field === "size"
      ? { id, label: item.label || id, reason: sizeReason(item) }
      : { id, label: item.name || id, reason: templateReason(item) };
  });
}

/**
 * How many items the workspace's stored list for a refused `field` ("size"
 * or "template") names, or null when the view has none to say (no view, no
 * stored list, another field). A refusal that can't name its items is
 * singular only when this is 1.
 */
export function storedCount(view, field) {
  const key = FIELDS[field]?.key;
  const list = key ? view?.settings?.[key] : null;
  return Array.isArray(list) ? list.length : null;
}

/** Of `sizes` (the form's), those this deployment can run. */
export function runnableSizes(sizes, view) {
  const sizeIds = ids(sizeChoices(view));
  return sizes.filter((id) => sizeIds.includes(id));
}

/** Of `chosen` (the form's templates), those that can be turned on here. */
const runnableTemplates = (chosen, view) => {
  const templateIds = ids(templateChoices(view));
  return chosen.filter((id) => templateIds.includes(id));
};

/**
 * Whether Sandbox settings shows a size an admin can turn on, from the same
 * settings read as `settingsOffersTemplates`. No view yet: false.
 */
export function settingsOffersSizes(view) {
  if (!view?.operator) return false;
  return ids(sizeChoices(view)).length > 0;
}

/**
 * Whether Settings can turn on something for a refused `field` ("size" or
 * "template"), so a refusal can lead there; the one source for the list, the
 * drawer and Settings.
 */
export function settingsCanOffer(view, field) {
  if (field === "size") return settingsOffersSizes(view);
  if (field === "template") return settingsOffersTemplates(view);
  return false;
}

/**
 * Effective upper bound for the workspace running-sandboxes limit.
 * When the deployment clamps `caps.maxActiveSandboxes` below the workspace/operator setting
 * (for example hosted ceilings), Settings validates and displays that effective ceiling
 * instead of advertising a larger `operator.maxActivePerWorkspace` that has no effect.
 * `maxActiveCeiling` is null while nobody says who sets the operator's number: the server
 * alone decides then what it takes. Also for a plan that allows none: no number fits, and
 * the other settings can still be saved. `by` is who sets it.
 */
export function effectiveMaxActiveCeiling(view) {
  const highest = highestSettingOf(view?.operator);
  if (!highest)
    return { maxActiveCeiling: null, by: null, clampedByDeployment: false };
  const { max: opMax, by } = highest;
  if (opMax === 0)
    return { maxActiveCeiling: null, by, clampedByDeployment: false };
  const effective = view?.caps?.maxActiveSandboxes;
  const stored = view?.settings?.maxActive;
  const clampedByDeployment =
    Number.isInteger(effective) &&
    effective >= 1 &&
    effective < opMax &&
    (stored == null || effective < stored);
  return {
    maxActiveCeiling: clampedByDeployment ? effective : opMax,
    by: clampedByDeployment ? "server" : by,
    clampedByDeployment,
  };
}

/**
 * Whether sandboxes here may have the network on. A workspace that has stored
 * nothing gets what the server makes of that: off, or on with an older one.
 */
const networkOn = ({ operator, settings, caps }) =>
  Boolean(
    operator.allowNetwork &&
      (settings?.allowNetwork ?? caps?.networkModes?.includes("full")),
  );

export function settingsFormFrom(view) {
  const { settings = {}, operator, caps } = view;
  const sizeIds = ids(sizeChoices(view));
  // What the card shows checked is what the workspace offers: the same
  // list the refusal names its kept items from.
  const sizes = offeredIds(view, "size");
  const runSizes = sizes.filter((id) => sizeIds.includes(id));
  const chosenTemplates = offeredIds(view, "template");
  const pick = (wanted, among) =>
    wanted.find((id) => id && among.includes(id)) ?? among[0] ?? "";
  const defaults = defaultTemplateChoices(
    templateChoices(view),
    chosenTemplates,
    runSizes,
  ).map((template) => template.id);
  return {
    sizes: orderSizes(sizes),
    templates: chosenTemplates,
    images: [...(settings.images ?? operator.images)],
    defaultSize: pick(
      [settings.defaultSize, operator.defaultSize, caps?.defaultSize],
      runSizes,
    ),
    defaultTemplate: pick(
      [
        settings.defaultTemplate,
        operator.defaultTemplate,
        caps?.defaultTemplate,
      ],
      defaults,
    ),
    allowNetwork: networkOn(view),
    // Empty: this workspace sets none, and the one that holds is not known.
    maxActive: String(
      settings.maxActive ??
        effectiveMaxActiveCeiling(view).maxActiveCeiling ??
        "",
    ),
    idleTtlSeconds: settings.idleTtlSeconds ?? operator.idleTtlSeconds,
  };
}

/**
 * Keep the defaults among what the form offers and this deployment can run: a
 * default size the form no longer offers moves to the first runnable size
 * offered, and a default template that is unchecked (or no longer fits the
 * runnable sizes offered) moves to the first eligible one. With no runnable
 * size offered, don't reset an otherwise valid default template. A kept item
 * is never a default.
 */
export function reconcileDefaults(form, view) {
  const runSizes = runnableSizes(form.sizes, view);
  const templates = defaultTemplateChoices(
    templateChoices(view),
    form.templates,
    runSizes,
  );
  return {
    ...form,
    defaultSize: runSizes.includes(form.defaultSize)
      ? form.defaultSize
      : runSizes[0] ?? "",
    defaultTemplate: templates.some(({ id }) => id === form.defaultTemplate)
      ? form.defaultTemplate
      : templates[0]?.id ?? "",
  };
}

export function toggle(list, value, order) {
  const next = list.includes(value)
    ? list.filter((item) => item !== value)
    : [...list, value];
  return order ? order.filter((item) => next.includes(item)) : next;
}

export function orderSizes(list) {
  return SIZE_ORDER.filter((id) => list.includes(id));
}

function sizeLabel(view, id) {
  return (view.caps?.sizes || []).find((size) => size.id === id)?.label || id;
}

/**
 * "Needs at least Medium, which this workspace does not offer", or null when it
 * fits. With no size offered at all the sizes say so; no template repeats it.
 */
export function templateFitNote(view, template, sizes) {
  if (sizes.length === 0 || templateFits(template, sizes)) return null;
  return `Needs at least ${sizeLabel(view, template.minSize)}, which this workspace does not offer`;
}

/** -> { field: message }; empty when the form can be saved. */
export function validateSettings(form, view) {
  const errors = {};
  const sizeIds = ids(sizeChoices(view));
  // Only sizes this deployment can run count: a kept size offers nothing.
  const runSizes = runnableSizes(form.sizes, view);
  // With no size this deployment can run at all, the refusal is the
  // deployment's (shown above the form); other settings can still be saved.
  if (sizeIds.length > 0 && runSizes.length === 0) {
    // Names the fix: one this deployment can run, by name.
    const first = sizeChoices(view).find((size) => size.selectable);
    errors.sizes = `Keep at least one size this deployment can run, such as ${first.label || first.id}.`;
  } else if (runSizes.length > 0 && !runSizes.includes(form.defaultSize)) {
    errors.defaultSize = "The default must be one of the sizes offered";
  }
  const templates = templateChoices(view);
  // Templates are judged against the sizes offered; with none offered, the
  // sizes' own error is the one thing to fix.
  if (ids(templates).length > 0 && runSizes.length > 0) {
    const find = (id) => templates.find((template) => template.id === id);
    const runTemplates = runnableTemplates(form.templates, view);
    const fitting = runTemplates.filter((id) =>
      templateFits(find(id), runSizes),
    );
    if (fitting.length === 0 && form.images.length === 0) {
      if (form.templates.length === 0)
        errors.templates = "Offer at least one template";
      else if (runTemplates.length === 0) {
        const first = templates.find((template) => template.selectable);
        errors.templates = `Keep at least one template this deployment can run, such as ${first.name || first.id}.`;
      } else
        errors.templates =
          "None of these templates fits the sizes offered; offer a bigger size or another template";
    } else if (fitting.length > 0) {
      if (!runTemplates.includes(form.defaultTemplate)) {
        errors.defaultTemplate =
          "The default must be one of the templates offered";
      } else if (!fitting.includes(form.defaultTemplate)) {
        errors.defaultTemplate = templateFitNote(
          view,
          find(form.defaultTemplate),
          runSizes,
        );
      }
    }
  }
  const { maxActiveCeiling } = effectiveMaxActiveCeiling(view);
  const max = Number(form.maxActive);
  if (maxActiveCeiling === null) {
    if (form.maxActive !== "" && (!Number.isInteger(max) || max < 1))
      errors.maxActive = "A whole number, 1 or more";
  } else if (!Number.isInteger(max) || max < 1 || max > maxActiveCeiling) {
    errors.maxActive = `A whole number from 1 to ${maxActiveCeiling}`;
  }
  return errors;
}

const sameSet = (a, b) =>
  a.length === b.length && a.every((item) => b.includes(item));

/** Whether the stored list left out something the operator offers. */
const narrowed = (stored, operatorList) =>
  stored !== undefined && !operatorList.every((id) => stored.includes(id));

/** Whether a list must be sent: narrower than every choice, or a kept item changed. */
const mustSend = (chosen, choiceIds, kept, stored, operatorList) =>
  !sameSet(chosen, choiceIds) ||
  narrowed(stored, operatorList) ||
  kept.some((id) => !chosen.includes(id));

/** The settings this form shows. */
const SHOWN = new Set([
  "sizes",
  "defaultSize",
  "templates",
  "defaultTemplate",
  "images",
  "allowNetwork",
  "maxActive",
  "idleTtlSeconds",
]);

/**
 * How long this workspace lets a command run, or null when it set no limit.
 * `stored` is above `seconds` when the operator now allows less: that is what
 * applies, and a save with more would be refused.
 */
export function commandLimit({ operator, settings }) {
  const stored = settings?.execMaxTimeoutSeconds;
  if (!Number.isFinite(stored)) return null;
  const most = operator.execMaxTimeoutSeconds;
  return { stored, seconds: stored > most ? most : stored };
}

/**
 * The switch for pages that run in a preview has a request of its own. A save
 * without it keeps it, and a save with nothing else in it changes only the
 * switch, so this form never sends it.
 */
const SAVED_ELSEWHERE = "previewRunInteractive";

/**
 * The stored settings this form does not show, for example a limit on how long
 * commands may run. A save replaces the whole record, so they go back as they
 * are: left out, they would be gone without a word. `without` names those that
 * the admin has decided to drop.
 */
function notShown(view, without) {
  const kept = Object.fromEntries(
    Object.entries(view.settings ?? {}).filter(
      ([key]) =>
        !SHOWN.has(key) && key !== SAVED_ELSEWHERE && !without.includes(key),
    ),
  );
  if (kept.execMaxTimeoutSeconds !== undefined)
    kept.execMaxTimeoutSeconds =
      commandLimit(view)?.seconds ?? kept.execMaxTimeoutSeconds;
  return kept;
}

/** What an admin calls a setting that this form does not show. */
const HIDDEN_NAMES = {
  agentAccessProfiles: "The list of access profiles of agents",
  agentEgressHosts: "The list of hosts that agents may reach",
  execMaxTimeoutSeconds: "The limit on how long a command may run",
  runtime: "The container runtime",
};

export const hiddenText = (names) =>
  names
    .map(
      (name) =>
        `${HIDDEN_NAMES[name] ?? `The setting "${name}"`} was set through the API, not on this page. Without it, this deployment's own setting applies.`,
    )
    .join(" ");

/** Settings this form does not show that the server names in its refusal. */
export function refusedHidden(error, payload) {
  const { field, fields } = error?.detail ?? {};
  const named = [field, ...(Array.isArray(fields) ? fields : [])]
    .filter((name) => typeof name === "string")
    .map((name) => name.split(/[.[]/)[0]);
  return [...new Set(named)].filter(
    (name) => Object.hasOwn(payload, name) && !SHOWN.has(name),
  );
}

const LISTS = ["sizes", "templates", "images"];

/** What `form` took away from and added to a list of `initial`, done to `now`. */
const sameChanges = (now, initial, form) => [
  ...now.filter((id) => form.includes(id) || !initial.includes(id)),
  ...form.filter((id) => !initial.includes(id) && !now.includes(id)),
];

/** The fields of the form that were changed since it was read. */
const changedIn = (form, initial) =>
  Object.keys(form).filter((field) =>
    LISTS.includes(field)
      ? !sameSet(form[field], initial[field])
      : form[field] !== initial[field],
  );

/**
 * The form over the settings as they are `now`: what was changed in it since it
 * was read (`initial`), and for the rest what is stored now. So a save doesn't
 * undo what somebody else changed while the page was open.
 */
export function formOver(now, initial, form) {
  const changed = changedIn(form, initial);
  const next = settingsFormFrom(now);
  for (const field of changed)
    next[field] = LISTS.includes(field)
      ? sameChanges(next[field], initial[field], form[field])
      : form[field];
  const fitting = reconcileDefaults(
    { ...next, sizes: orderSizes(next.sizes) },
    now,
  );
  // A default that was picked here is never swapped for another without a word.
  for (const field of ["defaultSize", "defaultTemplate"])
    if (changed.includes(field) && form[field]) fitting[field] = form[field];
  return fitting;
}

const FIELD_NAMES = {
  sizes: "Sizes",
  defaultSize: "Default size",
  templates: "Templates",
  defaultTemplate: "Default template",
  maxActive: "Running sandboxes limit",
};

// These depend on each other: a change to one can make another one not fit.
const OFFER = new Set(["sizes", "defaultSize", "templates", "defaultTemplate"]);

/** Why `next` (from `formOver`) can't be saved over the settings now, or null. */
export function clashText(next, now, initial, form) {
  const [clash] = Object.entries(validateSettings(next, now));
  if (!clash) return null;
  const [field, reason] = clash;
  const why = `${FIELD_NAMES[field]}: ${reason.replace(/\.$/, "")}`;
  const isMine = changedIn(form, initial).some(
    (one) => one === field || (OFFER.has(one) && OFFER.has(field)),
  );
  return isMine
    ? `your change no longer fits them. ${why}`
    : `they have to be put right first. ${why}`;
}

/**
 * The PUT body: what this form does not show, and only what narrows the
 * operator's layer. Every list holds what the form shows checked, in the order
 * Settings lists it: a size or template that cannot run here is sent only while
 * it is a kept item still checked (EE stored it; dropping it is the admin's
 * call). An empty list is never sent when nothing here can run: the workspace
 * then follows the operator. Defaults are only ever sizes and templates that
 * can run.
 */
export function buildSettingsPayload(form, view, { without = [] } = {}) {
  const { operator, settings = {} } = view;
  const body = notShown(view, without);
  const sizeIds = ids(sizeChoices(view));
  const keptS = keptSizes(view);
  if (
    (sizeIds.length > 0 || form.sizes.length > 0) &&
    mustSend(form.sizes, sizeIds, keptS, settings.sizes, operator.sizes)
  )
    body.sizes = orderSizes(form.sizes);
  if (
    form.defaultSize &&
    sizeIds.includes(form.defaultSize) &&
    form.defaultSize !== operator.defaultSize
  )
    body.defaultSize = form.defaultSize;
  const templates = templateChoices(view);
  const templateIds = ids(templates);
  const keptT = keptTemplates(view);
  if (
    (templateIds.length > 0 || form.templates.length > 0) &&
    mustSend(
      form.templates,
      templateIds,
      keptT,
      settings.templates,
      operator.templates,
    )
  )
    body.templates = templates
      .map((template) => template.id)
      .filter((id) => form.templates.includes(id));
  if (
    form.defaultTemplate &&
    templateIds.includes(form.defaultTemplate) &&
    form.templates.includes(form.defaultTemplate) &&
    form.defaultTemplate !== operator.defaultTemplate
  )
    body.defaultTemplate = form.defaultTemplate;
  if (operator.images.length > 0 && !sameSet(form.images, operator.images)) {
    body.images = form.images;
  }
  if (
    operator.allowNetwork &&
    (settings.allowNetwork !== undefined ||
      form.allowNetwork !== networkOn(view))
  )
    body.allowNetwork = form.allowNetwork;
  const { maxActiveCeiling, clampedByDeployment } =
    effectiveMaxActiveCeiling(view);
  const max = Number(form.maxActive);
  if (maxActiveCeiling === null) {
    if (form.maxActive !== "") body.maxActive = max;
  } else if (
    max !== operator.maxActivePerWorkspace &&
    !(
      clampedByDeployment &&
      max === maxActiveCeiling &&
      settings.maxActive === undefined
    )
  ) {
    body.maxActive = max;
  }
  if (form.idleTtlSeconds !== operator.idleTtlSeconds)
    body.idleTtlSeconds = form.idleTtlSeconds;
  return body;
}
