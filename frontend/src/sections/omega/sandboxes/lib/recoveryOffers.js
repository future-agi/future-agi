import { sizeRank } from "./createForm";

// Size and template recovery uses normalized facts only. An admitted pair and
// a pair that could work after a save are deliberately separate proofs.
const SIZE_SUBTITLE = "Review the sandbox sizes and limits for this workspace.";
const TEMPLATE_SUBTITLE =
  "Review sandbox templates and image permissions for this workspace.";
const FIT_SUBTITLE = "Review sandbox templates and the sizes they need.";
const BLOCKED = "Creation is still blocked";
const TEMPLATE_KINDS = [
  "image-missing",
  "size-fit",
  "image-limit",
  "restricted",
];
const SIZE_KINDS = ["host", "ceiling", "restricted"];
const UNITS = ["CPU", "GB", "GiB", "MB", "MiB", "KB", "KiB", "TB", "TiB"];

const distinct = (values) => [...new Set(values)];
const selected = (ids, id) => ids?.includes(id) === true;
const joinNames = (names) =>
  names.length < 2
    ? names.join("")
    : `${names.slice(0, -1).join(", ")} and ${names.at(-1)}`;
const measurements = (values) =>
  values.filter(
    ({ value, unit }) =>
      Number.isFinite(value) && value >= 0 && UNITS.includes(unit),
  );
const measureText = ({ value, unit }) =>
  `${value} ${unit}${unit === "CPU" && value !== 1 ? "s" : ""}`;
const endsSentence = (text) => `${text}.`;
const pairVerified = (pair) =>
  pair?.fit === "verified" && pair.formValid === true;
const isAvailable = (item) =>
  item?.available === true && item.refusedBy == null && !item.findings.length;

function findingEntries(field, rows, marker) {
  const valid = field === "size" ? SIZE_KINDS : TEMPLATE_KINDS;
  const scoped = marker?.findings ?? [];
  const rowFallback =
    field === "size"
      ? { host: "host", ceiling: "ceiling", operator: "restricted" }
      : { size: "size-fit", operator: "restricted" };
  const entries = rows.flatMap((item) => {
    const findings = [
      ...item.findings,
      ...scoped.filter(({ itemId }) => itemId === item.id),
    ].filter(
      ({ kind, itemId }) =>
        (itemId == null || itemId === item.id) && valid.includes(kind),
    );
    const fallback = rowFallback[item.refusedBy];
    if (fallback && !findings.some(({ kind }) => kind === fallback)) {
      findings.push({ kind: fallback, required: [], observed: [] });
    }
    return findings.map((finding) => ({ item, ...finding }));
  });
  return [
    ...entries,
    ...scoped.filter(
      ({ itemId, kind }) => itemId == null && valid.includes(kind),
    ),
  ];
}

// When membership is known, prioritize facts about that offer over facts
// about unrelated catalog rows. A known-empty offer doesn't erase safe caps
// findings; it just can't support a kept-membership line.
function blockedItems(items, ids, marker) {
  return items.filter((item) => {
    const scoped = marker?.findings.some(({ itemId }) => itemId === item.id);
    return (
      item.refusedBy !== "workspace" &&
      (item.available === false || scoped) &&
      (ids?.length
        ? ids.includes(item.id)
        : scoped || item.refusedBy != null || item.findings.length > 0)
    );
  });
}

function membershipLine(field, items, offer) {
  if (!(offer?.storedCount[field] > 0)) return [];
  const labels = (offer.offeredIds[field] ?? []).flatMap((id) =>
    items.filter((item) => item.id === id).map(({ label }) => label),
  );
  return labels.length
    ? [`Blocked ${field}s in the workspace offer: ${labels.join(", ")}.`]
    : [];
}

function sizeClauses(entries, mixed) {
  return distinct(
    entries.flatMap(({ kind, item, required, observed }) => {
      const name = item?.label;
      if (kind === "host") {
        const reported = measurements(observed);
        const comparisons = name
          ? measurements(required).flatMap((need) => {
              const measured = reported.find(
                ({ value, unit }) => unit === need.unit && value < need.value,
              );
              if (!measured) return [];
              const resource = need.unit === "CPU" ? "" : " of memory";
              return `${name} needs ${measureText(need)}${resource}, but the sandbox host has ${measureText(measured)}`;
            })
          : [];
        if (comparisons.length) return comparisons;
        return mixed && name
          ? `${name} exceeds the sandbox host's capacity`
          : "The sandbox host is too small for the blocked sizes";
      }
      if (kind === "ceiling") {
        const limit = measurements(observed).map(measureText);
        if (name && limit.length)
          return `${name} exceeds the deployment limit of ${joinNames(limit)}`;
        return mixed && name
          ? `${name} exceeds this deployment's sandbox limit`
          : "The blocked sizes exceed this deployment's sandbox limit";
      }
      return mixed && name
        ? `Deployment policy does not allow ${name}`
        : "Deployment policy does not allow the blocked sizes";
    }),
  );
}

function templateSubject(rows, sizes) {
  const labels = distinct(rows.map(({ label }) => label));
  const minimums = distinct(rows.map(({ minimumSizeId }) => minimumSizeId));
  return {
    affected: joinNames(labels),
    count: labels.length,
    minimum:
      minimums.length === 1
        ? sizes.find(({ id }) => id === minimums[0])?.label
        : null,
  };
}

function savedOfferLacksFittingSize(offeredIds, sizes, minimumSizeId) {
  const minimum = sizeRank(minimumSizeId);
  if (offeredIds == null || minimum < 0) return false;
  return offeredIds.every((id) => {
    const size = sizes.find((item) => item.id === id);
    const rank = sizeRank(id);
    return (
      size?.available === false ||
      (isAvailable(size) && rank >= 0 && rank < minimum)
    );
  });
}

function templateClause(
  kind,
  { count, affected, minimum, imageLimit, savedSizeMismatch },
) {
  switch (kind) {
    case "image-missing":
      return affected
        ? `The sandbox host doesn't have the ${count === 1 ? "image" : "images"} for ${affected}`
        : "The sandbox host doesn't have the images needed by the blocked templates";
    case "size-fit":
      return minimum && affected
        ? `${affected} ${count === 1 ? "needs" : "need"} at least ${minimum}, ${savedSizeMismatch ? "but this workspace doesn't offer a compatible size" : "but no compatible size is available to use"}`
        : "No available size meets the blocked templates' requirements";
    case "image-limit":
      return `The image for ${count === 1 ? affected : "at least one blocked template"} exceeds this deployment's image size limit${imageLimit ? ` of ${imageLimit}` : ""}`;
    case "restricted":
      return `Deployment policy does not allow ${affected || "the templates needed for creation"}`;
    default:
      return "The deployment did not say what prevents the templates from running";
  }
}

function templateDeployment(kind, { count, affected, minimum }) {
  switch (kind) {
    case "image-missing":
      return {
        change: `install the image for ${count === 1 ? affected : "at least one blocked template"} on the sandbox host`,
        next: "Check again after a required template image is installed.",
      };
    case "size-fit":
      return {
        change:
          count === 1 && minimum
            ? `make a size available that meets ${affected}'s minimum of ${minimum}`
            : "make a compatible size available for at least one blocked template",
        next: "Check again after a compatible sandbox size is available.",
      };
    case "image-limit": {
      const label = count === 1 ? affected : "at least one blocked template";
      return {
        change: `make an image for ${label} available within this deployment's size limit`,
        next: `Check again after the image for ${label} fits the size limit.`,
      };
    }
    case "restricted":
      return {
        change:
          count === 1
            ? `allow the ${affected} template on this deployment`
            : "allow at least one of the blocked templates on this deployment",
        next: "Check again after your deployment admin allows a usable template.",
      };
    default:
      return {
        change:
          "make at least one runnable sandbox template available on this deployment",
        next: "Check again after a usable template is available.",
      };
  }
}

const templateCopy = {
  "image-missing": [
    "Sandbox creation is blocked by missing template images",
    "Can't create sandboxes: a required template image is missing.",
    TEMPLATE_SUBTITLE,
  ],
  "size-fit": [
    "No available sandbox size fits the template(s)",
    "Can't create sandboxes: no compatible template can run.",
    FIT_SUBTITLE,
  ],
  "image-limit": [
    "A template image exceeds the size limit",
    "Can't create sandboxes: no compatible template can run.",
    FIT_SUBTITLE,
  ],
  restricted: [
    "Template restrictions block sandbox creation",
    "Can't create sandboxes: the templates are restricted on this deployment.",
    TEMPLATE_SUBTITLE,
  ],
  unknown: [
    "No usable sandbox template is available",
    "Can't create sandboxes: no usable template is available.",
    TEMPLATE_SUBTITLE,
  ],
};

function orderPairs(entries, caps, offered, pairOf) {
  const order = {
    size: distinct([
      ...(offered.size ?? []),
      ...caps.sizes.map(({ id }) => id),
    ]),
    template: distinct([
      ...(offered.template ?? []),
      ...caps.templates.map(({ id }) => id),
    ]),
  };
  const defaults = ({ sizeId, templateId }) =>
    sizeId === caps.defaultSizeId && templateId === caps.defaultTemplateId
      ? 0
      : 1;
  return [...entries].sort((a, b) => {
    const first = pairOf(a);
    const second = pairOf(b);
    return (
      Number(a.kind === "offer-both") - Number(b.kind === "offer-both") ||
      defaults(first) - defaults(second) ||
      order.size.indexOf(first.sizeId) - order.size.indexOf(second.sizeId) ||
      order.template.indexOf(first.templateId) -
        order.template.indexOf(second.templateId)
    );
  });
}

function admittedPair(answer, offer) {
  const { caps, candidates } = answer;
  return orderPairs(
    candidates.pairs.filter((pair) => pairVerified(pair)),
    caps,
    offer.offeredIds,
    (pair) => pair,
  )
    .map(({ sizeId, templateId }) => ({
      size: caps.sizes.find(({ id }) => id === sizeId),
      template: caps.templates.find(({ id }) => id === templateId),
    }))
    .find(
      ({ size, template }) =>
        isAvailable(size) &&
        isAvailable(template) &&
        (offer.offeredIds.size == null ||
          selected(offer.offeredIds.size, size.id)) &&
        (offer.offeredIds.template == null ||
          selected(offer.offeredIds.template, template.id)),
    );
}

function isExcluded(item, ids, excludedIds, allowedKinds = []) {
  return (
    selected(excludedIds, item.id) &&
    !selected(ids, item.id) &&
    ((item.refusedBy === "workspace" && item.available === false) ||
      (ids != null &&
        (isAvailable(item) || allowedKinds.includes(item.refusedBy)))) &&
    !item.findings.some(({ kind }) => !allowedKinds.includes(kind))
  );
}

function verifiedRepair(answer, context) {
  const { field, blocked, offer, canEdit, runnable, fitRows, subtype } =
    context;
  const { caps, candidates } = answer;
  const offered = offer?.offeredIds ?? { size: null, template: null };
  const proposed = candidates.repairs.filter(
    (repair) =>
      (canEdit || !repair.requiresEditEvidence) &&
      repair.netChange === true &&
      repair.save === "verified" &&
      pairVerified(repair.pair),
  );
  for (const { kind, pair, excludedIds, removeIds, badDefault } of orderPairs(
    proposed,
    caps,
    offered,
    (repair) => repair.pair,
  )) {
    const size = caps.sizes.find(({ id }) => id === pair.sizeId);
    const template = caps.templates.find(({ id }) => id === pair.templateId);
    if (!size || !template) continue;
    const addSize = isExcluded(size, offered.size, excludedIds.size);
    const fitOnly = template.findings.every(
      ({ kind: fact }) => fact === "size-fit",
    );
    const canFixFit = fitOnly && fitRows.some(({ id }) => id === template.id);
    const addTemplate = isExcluded(
      template,
      offered.template,
      excludedIds.template,
      addSize && fitOnly ? ["size", "size-fit"] : [],
    );
    const keepSize =
      isAvailable(size) &&
      (offered.size == null || selected(offered.size, size.id));
    const keepTemplate =
      (isAvailable(template) || (canFixFit && template.refusedBy === "size")) &&
      (offered.template == null || selected(offered.template, template.id));
    if (runnable) {
      if (
        kind === `cleanup-${field}` &&
        offer?.storedCount[field] > 0 &&
        keepSize &&
        keepTemplate &&
        removeIds.length &&
        (field === "size" ? size : template).id === runnable.id &&
        removeIds.every(
          (id) =>
            selected(offered[field], id) &&
            blocked.some((item) => item.id === id),
        )
      ) {
        const removed = offered[field]
          .filter((id) => removeIds.includes(id))
          .map((id) => blocked.find((item) => item.id === id).label);
        return {
          destination: `${field}s`,
          change: `remove ${joinNames(removed)} from the ${field} offer and keep ${runnable.label} available`,
        };
      }
      if (
        field === "size" &&
        kind === "size-default" &&
        badDefault === true &&
        addSize &&
        keepTemplate &&
        size.id !== caps.defaultSizeId
      ) {
        return {
          destination: "sizes",
          change: `offer ${size.label} and make it the default`,
        };
      }
      continue;
    }
    if (
      kind === "offer-both" &&
      addSize &&
      addTemplate &&
      (field === "size" || !["image-missing", "restricted"].includes(subtype))
    ) {
      return {
        destination: "sizes",
        change: `offer ${size.label} and the ${template.label} template so people can create a sandbox`,
      };
    }
    if (kind === "offer-size" && addSize && keepTemplate) {
      if (field === "size")
        return {
          destination: "sizes",
          change: `offer ${size.label} so people can create a sandbox`,
        };
      if (canFixFit)
        return {
          destination: "sizes",
          change: `offer ${size.label} so ${template.label} can run`,
        };
    }
    if (
      field === "template" &&
      kind === "offer-template" &&
      addTemplate &&
      keepSize
    ) {
      return {
        destination: "templates",
        change: `offer the ${template.label} template so people can create a sandbox`,
      };
    }
  }
  return null;
}

function sizeRecovery(answer, context, entries) {
  const { blocked, runnable, offer } = context;
  const clauses = sizeClauses(entries, runnable != null);
  const facts = clauses.length
    ? clauses
    : ["The deployment did not say what prevents these sizes from running"];
  const names =
    joinNames(blocked.map(({ label }) => label)) || "the blocked sandbox sizes";
  const kind = entries[0]?.kind;
  let change;
  if (runnable) {
    change =
      kind === "host"
        ? `provide a sandbox host that can run ${names}`
        : kind === "ceiling"
          ? `raise the deployment's sandbox size limit so ${names} can run`
          : `make ${names} available on this deployment`;
  } else {
    change =
      kind === "host"
        ? "provide a sandbox host that can run at least one size for this workspace"
        : kind === "ceiling"
          ? "raise the deployment's sandbox size limit enough to run at least one size for this workspace"
          : kind === "restricted"
            ? "make at least one sandbox size available on this deployment"
            : "make at least one runnable sandbox size available on this deployment";
  }
  return {
    cause: runnable ? "SIZE_SOME" : "SIZE_NONE",
    title: runnable
      ? "Some sandbox sizes can't run here"
      : "Sandbox creation is blocked by size",
    sentence: runnable
      ? `${facts[0]}; ${runnable.label} can run here.`
      : endsSentence(facts.join("; ")),
    headline: runnable ? "Some sizes still can't run here" : BLOCKED,
    next: "Check again after a usable size is available.",
    settingsSubtitle: runnable
      ? "Review the sizes people can use to create sandboxes."
      : SIZE_SUBTITLE,
    createReason: runnable
      ? null
      : "Can't create sandboxes: no usable size is available.",
    runnable: runnable?.label ?? null,
    change,
    ...verifiedRepair(answer, context),
    requestFacts: [
      ...membershipLine("size", blocked, offer),
      ...(runnable ? facts.slice(1).map(endsSentence) : []),
    ],
  };
}

function templateRecovery(answer, context, entries) {
  const { caps } = answer;
  const { blocked, runnable, offer, subtype } = context;
  const groups = distinct(entries.map(({ kind }) => kind)).map((kind) => {
    const relevant = entries.filter((entry) => entry.kind === kind);
    const rows = blocked.filter(({ id }) =>
      relevant.some(({ item }) => item?.id === id),
    );
    const limits =
      kind === "image-limit"
        ? distinct(
            relevant.flatMap(({ observed }) =>
              measurements(observed)
                .filter(({ unit }) => unit !== "CPU")
                .map(measureText),
            ),
          )
        : [];
    return {
      kind,
      ...templateSubject(rows, caps.sizes),
      imageLimit: limits.length === 1 ? limits[0] : null,
      savedSizeMismatch:
        kind === "size-fit" &&
        rows.length > 0 &&
        rows.every(({ minimumSizeId }) =>
          savedOfferLacksFittingSize(
            offer?.offeredIds.size,
            caps.sizes,
            minimumSizeId,
          ),
        ),
    };
  });
  const scopedSubject =
    groups.find(({ kind }) => kind === subtype) ??
    templateSubject(blocked, caps.sizes);
  const [title, createReason, settingsSubtitle] =
    templateCopy[subtype ?? "unknown"];
  const namedMissing = groups.find(
    ({ kind, count }) => kind === "image-missing" && count === 1,
  );
  const restricted = groups.find(({ kind }) => kind === "restricted");
  const clauses = groups.map((group) => {
    if (runnable && group.kind === "image-missing" && group.count === 1) {
      return `The ${group.affected} image is missing from the sandbox host`;
    }
    return templateClause(group.kind, group);
  });
  const fallback = runnable
    ? "The deployment did not give a reason for the blocked templates"
    : templateClause(null, {});
  const sentence = subtype
    ? templateClause(subtype, scopedSubject)
    : !runnable && groups.length === 2 && namedMissing && restricted
      ? `${namedMissing.affected} is missing its image, and ${templateClause("restricted", restricted).replace(/^Deployment/, "deployment")}`
      : runnable
        ? clauses[0] ?? fallback
        : clauses.join("; ") || fallback;
  const remainingFacts = subtype
    ? clauses.filter((clause) => clause !== sentence)
    : runnable
      ? clauses.slice(1)
      : [];
  const deployment = subtype
    ? templateDeployment(subtype, scopedSubject)
    : groups.length
      ? {
          ...templateDeployment(groups[0].kind, groups[0]),
          ...(!runnable && {
            next: "Check again after a usable template is available.",
          }),
        }
      : templateDeployment(null, scopedSubject);
  return {
    cause: runnable ? "TEMPLATE_SOME" : "TEMPLATE_NONE",
    title: runnable ? "Some sandbox templates can't run here" : title,
    sentence: runnable
      ? `${sentence}; ${runnable.label} can run here.`
      : endsSentence(sentence),
    headline: runnable ? "Some templates still can't run here" : BLOCKED,
    settingsSubtitle: runnable
      ? "Review the templates people can use to create sandboxes."
      : settingsSubtitle,
    createReason: runnable ? null : createReason,
    runnable: runnable?.label ?? null,
    ...deployment,
    ...verifiedRepair(answer, context),
    requestFacts: [
      ...membershipLine("template", blocked, offer),
      ...remainingFacts.map(endsSentence),
    ],
  };
}

function templateSubtype(marker, offeredIds, entries) {
  if (marker?.field !== "template") return null;
  if (!offeredIds?.length) {
    return TEMPLATE_KINDS.includes(marker.templateBlock)
      ? marker.templateBlock
      : null;
  }
  // Re-evaluate coverage for the authorized checked offer, not for the
  // catalog at large. An unrelated row cannot supply or defeat this proof.
  const kinds = distinct(entries.map(({ kind }) => kind));
  if (kinds.length !== 1) return null;
  const [kind] = kinds;
  const coversOffer =
    (marker.templateBlock === kind && entries.some(({ item }) => !item)) ||
    offeredIds.every((id) => entries.some(({ item }) => item?.id === id));
  return coversOffer ? kind : null;
}

function publicTemplateSubtype(marker, templates, entries) {
  if (marker?.field !== "template") return null;
  const affected = templates.filter(
    ({ refusedBy }) => refusedBy !== "workspace",
  );
  const kinds = distinct(entries.map(({ kind }) => kind));
  if (!affected.length || kinds.length !== 1) return null;
  const [kind] = kinds;
  return affected.every(
    ({ id, available, refusedBy }) =>
      (available === false ||
        (available === true &&
          refusedBy == null &&
          kind === "size-fit" &&
          marker.findings.some(
            (finding) => finding.itemId === id && finding.kind === kind,
          ))) &&
      entries.some(({ item }) => item?.id === id),
  )
    ? kind
    : null;
}

export function resolveOfferRecovery(answer, canEdit) {
  const { caps } = answer;
  const marker = caps.createRefusal;
  const offer =
    canEdit || answer.offer?.requiresEdit === false ? answer.offer : null;
  const hiddenOffer = !offer && answer.offer != null;
  const project = (field, blocked, runnable = null) => {
    const entries = findingEntries(field, blocked, marker);
    // templateBlock may describe only the checked offer, even though the
    // underlying findings are public. On revocation reprove across caps.
    const subtype = hiddenOffer
      ? publicTemplateSubtype(marker, caps.templates, entries)
      : templateSubtype(marker, offer?.offeredIds.template, entries);
    const fitRows = blocked.filter((item) =>
      entries.some(
        ({ kind, item: subject }) =>
          kind === "size-fit" && subject?.id === item.id,
      ),
    );
    const context = {
      field,
      blocked,
      runnable,
      offer,
      canEdit,
      fitRows,
      subtype,
    };
    return field === "size"
      ? sizeRecovery(answer, context, entries)
      : templateRecovery(answer, context, entries);
  };
  if (marker) {
    const { field } = marker;
    if (!marker.full || (field !== "size" && field !== "template")) return null;
    return project(
      field,
      blockedItems(caps[`${field}s`], offer?.offeredIds[field], marker),
    );
  }
  if (
    !offer ||
    answer.wire.marker ||
    answer.candidates.ordinaryFormUsable !== true
  )
    return null;
  const pair = admittedPair(answer, offer);
  if (!pair) return null;
  for (const field of ["size", "template"]) {
    const ids = offer.offeredIds[field];
    if (!ids?.length) continue;
    const blocked = blockedItems(caps[`${field}s`], ids);
    if (blocked.length) return project(field, blocked, pair[field]);
  }
  return null;
}
