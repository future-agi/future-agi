import { readQuery } from "src/utils/axios";

// What a report on a project and a report on a simulation run share: the setup
// they send, the credits they quote and the units they read.

export const DEFAULT_SAMPLE_SIZE = 300;
const MIN_SAMPLE_SIZE = 10;

export const isRunActive = (status?: string | null): boolean =>
  status === "pending" || status === "running";

export const clampSample = (size?: number | null): number =>
  Math.min(
    1000,
    Math.max(MIN_SAMPLE_SIZE, Math.round(size || DEFAULT_SAMPLE_SIZE)),
  );

interface DraftAttribute {
  key?: string;
  type?: string;
  description?: string;
  filter_by?: boolean;
}

interface ReportAttribute {
  key: string;
  type: string;
  description: string;
  filter_by: boolean;
}

export const cleanAttributes = (
  attributes: (DraftAttribute | null | undefined)[] = [],
): ReportAttribute[] =>
  attributes.flatMap((a) => {
    const key = a?.key?.trim();
    if (!a || !key) return [];
    return [
      {
        key,
        type: a.type || "boolean",
        description: (a.description || "").trim().slice(0, 300),
        filter_by: a.type === "boolean" ? Boolean(a.filter_by) : false,
      },
    ];
  });

export interface ReportDraft {
  name?: string;
  unit?: string;
  lens?: string;
  question?: string;
  agentDescription?: string;
  instructions?: string;
  attributes?: DraftAttribute[];
  sampleSize?: number | null;
}

export interface ReportConfig {
  name: string;
  unit?: string;
  lens?: string;
  question: string;
  agent_description: string;
  instructions: string;
  attributes: ReportAttribute[];
  sample_size?: number;
}

/** The config part shared by draft-preview and new-run requests. */
export function buildConfig(draft: ReportDraft): ReportConfig {
  const config: ReportConfig = {
    name: (draft.name || "").trim().slice(0, 255),
    unit: draft.unit,
    lens: draft.lens,
    question: (draft.question || "").trim().slice(0, 500),
    agent_description: (draft.agentDescription || "").trim().slice(0, 500),
    instructions: (draft.instructions || "").trim().slice(0, 1000),
    attributes: cleanAttributes(draft.attributes),
  };
  if (draft.sampleSize) config.sample_size = clampSample(draft.sampleSize);
  return config;
}

interface CreditEstimate {
  credits_estimate?: number | null;
  credit_limited?: boolean;
  credit_check_unavailable?: boolean;
  credits_left?: number | null;
  credit_max_sample?: number | null;
  credit_message?: string | null;
}

export const creditsFrom = (data?: CreditEstimate | null) =>
  data?.credits_estimate != null
    ? {
        estimate: data.credits_estimate,
        limited: Boolean(data.credit_limited),
        unavailable: Boolean(data.credit_check_unavailable),
        left: data.credits_left ?? null,
        maxSample: data.credit_max_sample ?? null,
        message: data.credit_message || null,
      }
    : null;

interface UnitsPage {
  units: object[];
  total: number;
}

/** One page of a report run's analysed units, from the route the report is kept on. */
export const fetchReportUnits = async (
  url: string,
  params: Record<string, unknown> = {},
  signal?: AbortSignal,
): Promise<UnitsPage> => {
  const response = await readQuery(url, {
    params: Object.fromEntries(
      Object.entries(params).filter(
        ([, value]) => value !== undefined && value !== null && value !== "",
      ),
    ),
    signal,
  });
  return response?.data?.result || { units: [], total: 0 };
};
