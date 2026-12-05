export const TAGS_AND_SUITES_TAB = {
  SUITES: "suites",
  TAGS: "tags",
} as const;

export type TagsAndSuitesTab =
  (typeof TAGS_AND_SUITES_TAB)[keyof typeof TAGS_AND_SUITES_TAB];

export interface ManagedTag {
  readonly id: string;
  readonly name: string;
  readonly count: number;
}
