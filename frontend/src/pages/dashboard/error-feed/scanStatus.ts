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
  readonly offCount: number;
  readonly activeCount: number;
  readonly totalChecked: number;
  readonly samplingRatePercent: number | null;
  readonly traceCount: number;
}

const CLEAN_STATE: ScanEmptyState = {
  kind: SCAN_EMPTY_KIND.CLEAN,
  singleProject: null,
  offCount: 0,
  activeCount: 0,
  totalChecked: 0,
  samplingRatePercent: null,
  traceCount: 0,
};

const projectHasTraces = (project: ProjectScanStatus): boolean =>
  (typeof project.last30DaysVol === "number" && project.last30DaysVol > 0) ||
  project.hasTraces === true;

/**
 * Distinguish an empty Error Feed because scanning is off (0% sampling — the
 * default for new Observe projects) or because sampling is active with incoming
 * traces whose scanning/grouping has not surfaced clusters yet, rather than
 * reassuring the user with "No errors — everything looks good!".
 *
 * Fails open to CLEAN when sampling metadata is unavailable so network issues
 * on the secondary check never break the Error Feed page.
 */
export function deriveScanEmptyState({
  scopedProjects,
  projectDetails,
}: {
  scopedProjects: readonly ObserveProjectOption[];
  projectDetails: readonly ProjectScanStatus[];
}): ScanEmptyState {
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
    return {
      kind: SCAN_EMPTY_KIND.OFF,
      singleProject: singleScoped,
      offCount: offProjects.length,
      activeCount: 0,
      totalChecked: known.length,
      samplingRatePercent: 0,
      traceCount: offWithTraces.reduce(
        (sum, item) => sum + (item.last30DaysVol ?? 0),
        0,
      ),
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
      offCount: offProjects.length,
      activeCount: activeProjects.length,
      totalChecked: known.length,
      samplingRatePercent: ratePercent,
      traceCount: activeWithTraces.reduce(
        (sum, item) => sum + (item.last30DaysVol ?? 0),
        0,
      ),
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
      offCount: offWithTraces.length,
      activeCount: activeProjects.length,
      totalChecked: known.length,
      samplingRatePercent: 0,
      traceCount: offWithTraces.reduce(
        (sum, item) => sum + (item.last30DaysVol ?? 0),
        0,
      ),
    };
  }

  return {
    ...CLEAN_STATE,
    singleProject: singleScoped,
    offCount: offProjects.length,
    activeCount: activeProjects.length,
    totalChecked: known.length,
  };
}
