export const SCAN_EMPTY_KIND = {
  OFF: "off",
  SCANNING: "scanning",
  CLEAN: "clean",
} as const;

export type ScanEmptyKind =
  (typeof SCAN_EMPTY_KIND)[keyof typeof SCAN_EMPTY_KIND];

export interface ObserveProjectOption {
  readonly value: string;
  readonly label: string;
  readonly last30DaysVol?: number | null;
  readonly lastActive?: string | null;
}

export interface ProjectScanStatus {
  readonly id: string;
  readonly name: string;
  readonly samplingRate: number | null;
  readonly last30DaysVol: number | null;
  readonly hasTraces?: boolean;
}

export interface ScanEmptyState {
  readonly kind: ScanEmptyKind;
  readonly singleProject: {
    readonly value: string;
    readonly label: string;
  } | null;
  readonly allProjectsOff: boolean;
  readonly offCount: number;
  readonly samplingRatePercent: number | null;
}

const CLEAN_STATE: ScanEmptyState = {
  kind: SCAN_EMPTY_KIND.CLEAN,
  singleProject: null,
  allProjectsOff: false,
  offCount: 0,
  samplingRatePercent: null,
};

const projectHasTraces = (project: ProjectScanStatus): boolean =>
  (typeof project.last30DaysVol === "number" && project.last30DaysVol > 0) ||
  project.hasTraces === true;

/**
 * Distinguish an empty Error Feed because scanning is off (0% sampling — the
 * default for new Observe projects) or because sampling is active on projects
 * with recent traces, rather than reassuring the user with "No errors —
 * everything looks good!".
 *
 * Fails open to CLEAN when any project-detail read failed, when sampling
 * metadata is unavailable, or when the org's project list exceeded the
 * inspection cap and none of the checked projects had active sampling.
 */
export function deriveScanEmptyState({
  scopedProjects,
  projectDetails,
  hasError = false,
  truncated = false,
}: {
  scopedProjects: readonly ObserveProjectOption[];
  projectDetails: readonly ProjectScanStatus[];
  hasError?: boolean;
  truncated?: boolean;
}): ScanEmptyState {
  if (hasError) return CLEAN_STATE;

  const known = projectDetails.filter(
    (item): item is ProjectScanStatus & { samplingRate: number } =>
      typeof item.samplingRate === "number" &&
      Number.isFinite(item.samplingRate),
  );
  if (known.length === 0) return CLEAN_STATE;

  const singleScoped =
    scopedProjects.length === 1
      ? { value: scopedProjects[0].value, label: scopedProjects[0].label }
      : null;

  const offProjects = known.filter((item) => item.samplingRate <= 0);
  const activeProjects = known.filter((item) => item.samplingRate > 0);
  const activeWithTraces = activeProjects.filter(projectHasTraces);
  const offWithTraces = offProjects.filter(projectHasTraces);

  if (activeProjects.length === 0) {
    if (truncated) return CLEAN_STATE;
    return {
      kind: SCAN_EMPTY_KIND.OFF,
      singleProject: singleScoped,
      allProjectsOff: true,
      offCount: offProjects.length,
      samplingRatePercent: 0,
    };
  }

  if (activeWithTraces.length > 0) {
    const ratePercent =
      singleScoped && activeProjects.length === 1
        ? Math.round(activeProjects[0].samplingRate * 100)
        : null;
    return {
      kind: SCAN_EMPTY_KIND.SCANNING,
      singleProject: singleScoped,
      allProjectsOff: false,
      offCount: offProjects.length,
      samplingRatePercent: ratePercent,
    };
  }

  if (offWithTraces.length > 0) {
    const onlyOffWithTraces =
      offWithTraces.length === 1
        ? { value: offWithTraces[0].id, label: offWithTraces[0].name }
        : null;
    return {
      kind: SCAN_EMPTY_KIND.OFF,
      singleProject: singleScoped ?? onlyOffWithTraces,
      allProjectsOff: false,
      offCount: offWithTraces.length,
      samplingRatePercent: 0,
    };
  }

  return CLEAN_STATE;
}
