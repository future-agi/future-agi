import { paths } from "src/routes/paths";

export const SOURCE_DIAGNOSTIC_MESSAGES = {
  source_parse_failed:
    "This file couldn't be read. Check that it isn't damaged, password-protected, or in an unsupported format.",
  source_no_extractable_text:
    "This document has no readable text. Upload a text-based copy instead of a scanned image.",
  source_parser_dependency_missing:
    "The document reader is temporarily unavailable. Try again in a moment.",
  source_processor_unavailable:
    "The document reader is unavailable right now. Try again in a moment.",
  source_prepare_dispatch_failed: "Reading couldn't start. Try again.",
  source_read_timed_out:
    "Reading this file took too long. Split it into smaller files, or try again.",
  source_text_unstorable:
    "Some text in this file couldn't be saved. Re-export or save a fresh copy and upload it again.",
  source_request_invalid:
    "This file couldn't be sent to the reader. Remove it and add it again.",
  source_processor_invalid:
    "The document reader returned an unreadable response. Try again.",
  source_processor_failed:
    "The document reader encountered an error while reading this file. Try again, or remove this file.",
  source_processor_empty_response:
    "The document reader returned no response for this file. Try again, or remove this file.",
  source_snapshot_invalid:
    "The saved source snapshot couldn't be verified. Remove the file and add it again.",
  source_content_unavailable:
    "The uploaded file could not be found. Upload it again, or remove it from this build.",
  source_too_large:
    "This file exceeds the maximum supported size. Upload a smaller file.",
  source_limit_exceeded:
    "This source exceeds the size or page limit. Split or shorten the file and upload it again.",
  source_unsupported_type:
    "This file format isn't supported. Upload a supported file type such as PDF, CSV, JSON, or text.",
  source_content_flagged:
    "Content review blocked this file. Check its contents before uploading again.",
  source_privacy_unresolved:
    "Personal data needs review before this file can be used.",
  source_schema_ambiguous: "Choose the table to use for these records.",
  source_schema_needs_repair: "Review the column types and row identifier.",
  source_workbook_invalid:
    "This spreadsheet couldn't be read. Save it again as a valid .xlsx or .csv file.",
  source_workbook_multiple_sheets:
    "This workbook has multiple sheets. Export the sheet you want as its own file and upload it.",
  source_workbook_needs_repair:
    "Review the spreadsheet sheets and columns before preparing it again.",
  source_selection_empty: "No sources were selected to read.",
  source_duplicate:
    "This file was already attached. Remove the duplicate source.",
};

export const FALLBACK_SOURCE_DIAGNOSTIC_MESSAGE =
  "This source couldn't be read. Check the file and try again, or remove it.";

// Prefer the server's sanitized per-diagnostic reason (e.g. password-protected
// PDF, page limit, no extractable text) before falling back to the code map.
export const sourceDiagnosticMessage = (diagnostic) => {
  const serverMessage =
    typeof diagnostic?.message === "string" ? diagnostic.message.trim() : "";
  if (serverMessage) return serverMessage;
  if (diagnostic?.code && SOURCE_DIAGNOSTIC_MESSAGES[diagnostic.code]) {
    return SOURCE_DIAGNOSTIC_MESSAGES[diagnostic.code];
  }
  return FALLBACK_SOURCE_DIAGNOSTIC_MESSAGE;
};

export const sourceAcceptanceErrorMessage = (code) =>
  SOURCE_DIAGNOSTIC_MESSAGES[code] ||
  "The sources could not be added. Try again.";

export function readableField(name) {
  const short = String(name ?? "")
    .split("/")
    .at(-1);
  try {
    return decodeURIComponent(short);
  } catch {
    return short;
  }
}

export const buildSourceReview = (draft, decisions = {}) => {
  const sources = draft?.sources || [];
  const proposals = draft?.proposals || {};
  const {
    testedAgent = true,
    acceptedMappingIndexes = [],
    stableMappingIndexes,
    acceptedRuleIds = [],
    acceptedRelationshipIndexes = [],
    personalDataModes = {},
  } = decisions;
  const audience = { tested_agent: testedAgent, participant_ids: [] };

  return {
    expected_draft_digest: draft.draft_digest,
    record_reviews: sources
      .filter((source) => source.pin?.role === "seed_records")
      .map((source) => {
        const fields = (proposals.field_mappings || [])
          .map((proposal, index) => ({ proposal, index }))
          .filter(
            ({ proposal, index }) =>
              proposal.source_id === source.pin.source_id &&
              acceptedMappingIndexes.includes(index),
          )
          .map(({ proposal, index }) =>
            stableMappingIndexes
              ? {
                  ...proposal.mapping,
                  is_stable_id: stableMappingIndexes.includes(index),
                }
              : proposal.mapping,
          );
        return {
          source_id: source.pin.source_id,
          audience,
          personal_data_mode: personalDataModes[source.pin.source_id] || "none",
          fields,
        };
      }),
    policy_reviews: sources
      .filter((source) => source.pin?.role === "policy")
      .map((source) => {
        const statements = new Map(
          (source.statements || []).map((statement) => [
            statement.statement_id,
            statement,
          ]),
        );
        return {
          source_id: source.pin.source_id,
          audience,
          rules: (proposals.policy_rules || [])
            .filter((proposal) => statements.has(proposal.statement_id))
            .map((proposal) => ({
              proposal,
              decision:
                proposal.status === "supported" &&
                !clipped(statements.get(proposal.statement_id)) &&
                acceptedRuleIds.includes(proposal.rule_id)
                  ? "accepted"
                  : "reference_only",
            })),
        };
      }),
    reference_reviews: sources
      .filter((source) => source.pin?.role === "reference")
      .map((source) => ({ source_id: source.pin.source_id, audience })),
    relationships: (proposals.relationships || [])
      .filter((_, index) => acceptedRelationshipIndexes.includes(index))
      .map((proposal) => proposal.relationship),
  };
};

// Old previews omitted the flag and may end exactly at the excerpt limit.
const clipped = (statement) =>
  statement?.text_truncated ?? (statement?.text?.length ?? 0) >= 2000;

// A file's first line that only repeats its name or says "X policy" is a title, not a passage.
export function isHeading(source, statement, index, list) {
  if (index !== 0 || list.length < 2) return false;
  const words = (text) =>
    text
      .toLowerCase()
      .replace(/[^\p{L}\p{N}]+/gu, " ")
      .trim();
  const [firstLine, ...rest] = statement.text.trim().split(/\r?\n/);
  return (
    words(statement.text) ===
      words((source.filename || "").replace(/\.[^.]+$/, "")) ||
    (firstLine.trim().split(/\s+/).length <= 8 &&
      /^(?:[\p{L}-]+\s+){0,6}(?:policy|policies|guidelines|handbook)$/iu.test(
        firstLine.trim(),
      ) &&
      rest.every(
        (line) =>
          !line.trim() || /^(?:policy\s+)?version\s*:/i.test(line.trim()),
      ))
  );
}

// A rule can be ticked when the server can check it: supported, titled and not clipped.
function checkableRules(preview) {
  const statements = new Map(
    (preview?.sources || []).flatMap((source) =>
      (source.statements || []).map((statement) => [
        statement.statement_id,
        { source, statement },
      ]),
    ),
  );
  return (preview?.proposals?.policy_rules || []).flatMap((rule) => {
    const found = statements.get(rule.statement_id);
    return rule.status === "supported" &&
      rule.title &&
      found?.statement.text &&
      !clipped(found.statement)
      ? [{ rule, ...found }]
      : [];
  });
}

export const checkableRuleIds = (preview) =>
  checkableRules(preview).map(({ rule }) => rule.rule_id);

const pageRef = (source, statement) =>
  [source.filename, statement.page != null && `page ${statement.page}`]
    .filter(Boolean)
    .join(", ");

/**
 * The review as `groupProposals` items: a rule per checkable rule, one
 * background item per text file (its other passages), and a personal data
 * item per file that needs a choice. Records files aren't items: their
 * column decisions stay with the panel.
 */
export function reviewItems(preview, { testedAgent } = {}) {
  const rules = checkableRules(preview);
  const ruled = new Set(rules.map(({ statement }) => statement.statement_id));
  const items = rules.map(({ rule, source, statement }) => ({
    id: rule.rule_id,
    kind: "rule",
    title: rule.title,
    cite: {
      sourceId: source.pin.source_id,
      ref: pageRef(source, statement),
      excerpt: statement.text,
    },
  }));
  const sources = preview?.sources || [];
  for (const source of sources) {
    const { pin, filename, statements } = source;
    // A repair preview carries counts only, with nothing to read yet.
    if (pin?.role === "seed_records" || !statements) continue;
    const passages = statements
      .filter((statement) => statement.text)
      .filter(
        (statement, index, list) => !isHeading(source, statement, index, list),
      )
      .filter((statement) => !ruled.has(statement.statement_id));
    const withheld = statements.some((statement) => !statement.text);
    if (!passages.length && !withheld) continue;
    const pages = new Set(
      statements
        .map((statement) => statement.page)
        .filter((page) => page != null),
    ).size;
    items.push({
      id: `${pin.source_id}:reference`,
      kind: "reference",
      title: filename,
      cite: {
        sourceId: pin.source_id,
        ref: filename,
        ...(source.origin?.kind === "knowledge_base" && {
          href: source.origin.kb_id
            ? `${paths.dashboard.knowledge_base}/${encodeURIComponent(source.origin.kb_id)}`
            : paths.dashboard.knowledge_base,
        }),
      },
      role: pin.role,
      testedAgent,
      rules: rules.filter((one) => one.source === source).length,
      // Read counts the whole file, not only the passages left as background.
      read: {
        sections: pages,
        words: statements
          .filter((statement) => statement.text)
          .reduce((sum, { text }) => sum + text.trim().split(/\s+/).length, 0),
        passages: passages.map((statement) => ({
          id: statement.statement_id,
          where: statement.page != null ? String(statement.page) : "",
          text: clipped(statement) ? `${statement.text}…` : statement.text,
        })),
      },
      pages,
      withheld,
    });
  }
  const personal = new Set([
    ...(preview?.proposals?.field_mappings || [])
      .filter(({ mapping }) => mapping?.personal_data)
      .map(({ source_id }) => source_id),
    ...sources
      .filter(
        ({ pin, fields }) =>
          pin?.role === "seed_records" &&
          fields?.some((field) => field.personal_data_suspected),
      )
      .map(({ pin }) => pin.source_id),
    ...(preview?.diagnostics || [])
      .filter(
        (d) =>
          d.code === "source_privacy_unresolved" &&
          sources.some(
            (s) =>
              s.pin.source_id === d.span?.source_id &&
              s.pin.role !== "seed_records",
          ),
      )
      .map((d) => d.span.source_id),
  ]);
  for (const source of sources) {
    if (personal.has(source.pin.source_id))
      items.push({
        id: `${source.pin.source_id}:personal`,
        kind: "personal",
        sourceId: source.pin.source_id,
        title: `Personal data in ${source.filename}`,
      });
  }
  return items;
}
