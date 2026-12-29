import {
  PREFLIGHT_STATUS_RANK,
  normalizePreflightCheck,
} from "src/api/simulate-environments/preflightChecks";
import {
  choiceKeysHint,
  requirementDetail,
  unmetChoices,
} from "../../../panels/preflightCopy";
import { isUncheckedProbe, keyGate } from "../../../panels/keyGate";
import { checkOfProbe, fieldsOfCheck } from "../../../panels/preflightChecks";
import type {
  CredentialChoice,
  CredentialProbe,
  PreflightResult,
} from "./panelBuild.types";

export interface PreflightCheckRow {
  key: string;
  label?: string;
  detail?: string;
  fix?: string | null;
  evidence: string[];
  status: string;
  role?: string;
  word?: string;
  ok: boolean;
  missing?: boolean;
  unreached?: boolean;
  serverCheck?: boolean;
  fields?: string[];
}

const STATUS_RANK: Record<string, number | undefined> = PREFLIGHT_STATUS_RANK;

const probeWord = (probe: CredentialProbe) => {
  if (probe.ok) return "Verified";
  if (probe.rejected) return "Rejected";
  return isUncheckedProbe(probe) ? "Not checked" : "Failed";
};

export function candidatesOf(result?: PreflightResult | null): string[] {
  const listed = result?.source?.candidates;
  const fromSource = Array.isArray(listed) ? listed : [];
  const fromChecks = (result?.checks || []).flatMap((check) =>
    Array.isArray(check?.candidates) ? check.candidates : [],
  );
  return [...new Set([...fromSource, ...fromChecks].filter(Boolean))];
}

const CREDENTIAL_REQUIREMENT_CHECK_IDS = new Set<string | undefined>([
  "credentials_present",
  "credential_files",
]);
const CREDENTIAL_PROBE_CHECK_IDS = new Set<string | undefined>([
  "credentials_valid",
  "provider_target",
  "phone_routing",
]);

// The rows a finished preflight lists, from static checks[] and the credential report.
export function checksOf(
  result: PreflightResult | null | undefined,
  probeOutcomes: boolean,
): PreflightCheckRow[] {
  const listed = result?.checks;
  const serverChecks = Array.isArray(listed) ? listed : [];
  const credentials = result?.credentials;
  const hasRequirementDetail = Boolean(
    credentials &&
      ((credentials.requirements || []).some(
        (r) => r.required || r.status === "configured",
      ) ||
        unmetChoices(result).length > 0),
  );
  const hasProbeDetail = Boolean(
    credentials && (credentials.probe || []).length > 0,
  );

  // Avoid duplicating legacy credential/source summary rows when the credential
  // report already renders the detailed per-key / per-provider rows (unless the
  // check itself carries a blocking status, reason_code, or path:line evidence).
  const checkRows = serverChecks
    .filter((check) => {
      if (
        hasRequirementDetail &&
        CREDENTIAL_REQUIREMENT_CHECK_IDS.has(check?.id) &&
        check?.status !== "block" &&
        !(Array.isArray(check?.evidence) && check.evidence.length > 0)
      ) {
        return false;
      }
      if (
        check?.status === "block" ||
        check?.reason_code ||
        (Array.isArray(check?.evidence) && check.evidence.length > 0)
      ) {
        return true;
      }
      if (
        credentials &&
        check?.id === "source" &&
        check?.status === "passed" &&
        !check?.detail
      ) {
        return false;
      }
      if (hasProbeDetail && CREDENTIAL_PROBE_CHECK_IDS.has(check?.id)) {
        return false;
      }
      return true;
    })
    .map((check, index) => ({
      ...normalizePreflightCheck(check, index),
      serverCheck:
        Boolean(credentials) &&
        (check?.status === "failed" || check?.status === "block"),
      fields:
        check?.status === "failed" ||
        check?.status === "block" ||
        check?.status === "warn"
          ? fieldsOfCheck(check)
          : [],
    }));

  if (!credentials && !checkRows.length) {
    return [
      {
        key: "report",
        label: "Credential report",
        detail: "Preflight did not return one. Re-run before building.",
        evidence: [],
        status: "block",
        role: "danger",
        word: "Failed",
        ok: false,
      },
    ];
  }

  let credentialRows: PreflightCheckRow[] = [];
  if (credentials) {
    const probes = credentials.probe || [];
    const accepted = new Set(
      probes.filter((p) => p.ok).flatMap((p) => p.aliases || []),
    );
    const { rejectedBy } = keyGate(result);
    const rejected = new Set(Object.keys(rejectedBy));
    const presentWord = (name: string) => {
      if (rejected.has(name)) return "Rejected";
      return accepted.has(name) ? "Verified" : "Provided";
    };
    const requirements = (credentials.requirements || [])
      .filter((r) => r.required || r.status === "configured")
      .map((r) => {
        const ok = r.status !== "missing" && !rejected.has(r.environment_name);
        return {
          key: `req:${r.environment_name}:${r.purpose}`,
          label: r.environment_name,
          detail: `${requirementDetail(r, rejectedBy)}${r.kind === "file" ? " · Credential file" : ""}`,
          evidence: [],
          status: ok ? "pass" : "block",
          ok,
          missing: r.status === "missing",
          word:
            r.status === "missing"
              ? "Missing"
              : presentWord(r.environment_name),
        };
      });
    const choices = unmetChoices(result).map((c: CredentialChoice) => ({
      key: `choice:${c.id}`,
      label: c.purpose || "Credential set",
      detail: choiceKeysHint(c),
      evidence: [],
      status: "block",
      ok: false,
      missing: true,
      word: "Missing",
    }));
    const probeRows = probes.map((p) => {
      const ok = !!p.ok;
      return {
        key: `probe:${p.provider}:${(p.aliases || []).join(",")}`,
        label: p.label,
        detail: p.message,
        evidence: [],
        status: ok ? "pass" : "block",
        ok,
        fields: ok ? [] : fieldsOfCheck(checkOfProbe(result, p)),
        ...(probeOutcomes && {
          word: probeWord(p),
          unreached: isUncheckedProbe(p),
        }),
      };
    });
    credentialRows = [...requirements, ...choices, ...probeRows];
  }

  return [...checkRows, ...credentialRows].sort(
    (a, b) => (STATUS_RANK[a.status] ?? 2) - (STATUS_RANK[b.status] ?? 2),
  );
}
