import type { HarnessImageWorldResponseApi } from "src/generated/api-contracts/api.schemas";
import { PII_ACTION_OPTIONS } from "src/api/simulate-environments/containerImageWorlds";
import { listOf } from "../containerImageUtils";

export type ReviewSection =
  | "tables"
  | "tools"
  | "personal_data"
  | "relationships";

interface PersonalDataColumn {
  table: string;
  column: string;
  kind?: string;
  action?: string;
}

/** An inspected image. The contract types every list item as text only, so the lists are typed here. */
export interface ImageWorld
  extends Pick<HarnessImageWorldResponseApi, "id" | "status">,
    Partial<
      Pick<
        HarnessImageWorldResponseApi,
        | "name"
        | "image_ref"
        | "runtime"
        | "design_job_id"
        | "resolved_image_digest"
        | "release_digest"
        | "inspected_at"
        | "created_at"
      >
    > {
  tables: {
    name: string;
    columns?: unknown[];
    column_count?: number;
    row_count?: number;
  }[];
  tools: {
    name?: string;
    label?: string;
    description?: string;
    effect?: string;
    mutates_state?: boolean;
  }[];
  personal_data: PersonalDataColumn[];
  relationships: {
    from_table: string;
    from_column: string;
    to_table: string;
    to_column: string;
  }[];
  reviews: Partial<Record<ReviewSection, boolean>>;
  /** Each build check's result: `passed`, `failed` or `not_run`. */
  checks?: Record<string, string>;
  check_details?: Record<string, string>;
  artifact_sources?: { tables?: string; tools?: string };
  stages?: unknown;
  not_read?: (string | { id?: string; title?: string; label?: string })[];
}

export const REVIEW_LABELS: Record<ReviewSection, string> = {
  tables: "Tables",
  tools: "Tools",
  personal_data: "Personal data",
  relationships: "Relationships",
};

const REVIEW_SECTIONS: ReviewSection[] = [
  "tables",
  "tools",
  "personal_data",
  "relationships",
];

export const missingReviews = (world: ImageWorld) =>
  REVIEW_SECTIONS.filter((section) => !world.reviews?.[section]);

export const personalDataKey = ({ table, column }: PersonalDataColumn) =>
  `${table}.${column}`;

export const personalDataAction = ({ action }: PersonalDataColumn): string =>
  PII_ACTION_OPTIONS.find((option) => option.id === action)?.id ??
  PII_ACTION_OPTIONS[0].id;

/** Every column's action, with one of them changed. */
export const personalDataActions = (
  world: ImageWorld,
  changedKey: string,
  nextAction: string,
): Record<string, string> =>
  Object.fromEntries(
    (world.personal_data || []).map((column) => {
      const key = personalDataKey(column);
      return [
        key,
        key === changedKey ? nextAction : personalDataAction(column),
      ];
    }),
  );

export const isPublished = (world: ImageWorld | null) =>
  world?.status === "published";

export const isBuilding = (world: ImageWorld | null) =>
  world?.status === "building";

/** Published, or building in an environment of its own: nothing here can change it. */
export const isLocked = (world: ImageWorld | null) =>
  isPublished(world) || (isBuilding(world) && Boolean(world?.design_job_id));

export function footerHintFor(world: ImageWorld | null, nameInvalid: boolean) {
  if (isPublished(world)) {
    return "Published as a private environment release in your organization.";
  }
  if (isBuilding(world)) {
    return "This environment is building in your workspace.";
  }
  if (nameInvalid) {
    return "Fix the world name format before building (lowercase letters, numbers, and underscores).";
  }
  if (!world) {
    return "The image is never started; unsupported or empty images are refused, not guessed at.";
  }
  const missing = missingReviews(world);
  if (missing.length) {
    const labels = missing.map((section) => REVIEW_LABELS[section]);
    const total = REVIEW_SECTIONS.length;
    return `Next: tick Looks right on ${listOf(labels)} first (${total - missing.length} of ${total} reviewed).`;
  }
  return "Building proves it resets and grades (4 checks) and writes starter scenarios.";
}
