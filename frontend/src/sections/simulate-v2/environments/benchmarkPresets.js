/*
  The benchmarks the Import benchmark drawer offers (T26), and how a choice
  becomes a check result and a locked release. Mocked: the numbers are what
  the pinned reference run would say.
*/
export const BENCH_PRESETS = [
  {
    id: "tau",
    name: "τ-bench",
    upstream: "github.com/sierra-research/tau-bench",
    licence: "MIT",
    needsAccess: false,
    idBase: "tau",
    grader: "τ-bench's own grader (final database match)",
    pins: [
      { pin: "14bf0ef", release: "1.0", note: "tested" },
      { pin: "9c2e41a", release: "1.1", note: "newer" },
    ],
    datasets: [
      {
        id: "retail",
        label: "Retail",
        part: "retail",
        total: 115,
        unit: "retail test tasks",
        train: true,
        template: "env-bench-tau-retail",
      },
      {
        id: "airline",
        label: "Airline",
        part: "airline",
        total: 50,
        unit: "airline test tasks",
        train: false,
        template: "env-bench-tau-airline",
      },
    ],
  },
  {
    id: "tau2",
    name: "τ²-bench",
    upstream: "github.com/sierra-research/tau2-bench",
    licence: "MIT",
    needsAccess: false,
    idBase: "tau2",
    grader: "τ²-bench's own grader (database state and action checks)",
    note: "Not comparable with τ-bench 1.x",
    pins: [{ pin: "v1.0.1", release: "1.0.1", note: "tested" }],
    datasets: [
      {
        id: "retail",
        label: "Retail",
        part: "retail",
        total: 114,
        unit: "retail test tasks",
        train: true,
        template: "env-bench-tau2-retail",
      },
    ],
  },
  {
    id: "terminal",
    name: "Terminal-Bench",
    upstream: "github.com/laude-institute/terminal-bench",
    licence: "Apache-2.0",
    needsAccess: false,
    idBase: "tb",
    grader: "Each task's own tests, run in its container",
    pins: [{ pin: "v0.2.1", release: "0.2.1", note: "tested" }],
    datasets: [
      {
        id: "core",
        label: "Core",
        part: "",
        total: 80,
        unit: "tasks",
        train: false,
        template: "env-bench-terminal",
      },
    ],
  },
  {
    id: "repo",
    name: "From a GitHub repo",
    upstream: "Your repository",
    licence: "The repository's own",
    needsAccess: true,
    idBase: "repo",
    grader: "The grader in the repository",
    pins: [{ pin: "main", release: "0.1", note: "latest" }],
    datasets: [
      {
        id: "default",
        label: "Default",
        part: "",
        total: 60,
        unit: "tasks",
        train: true,
        template: "env-bench-terminal",
      },
    ],
  },
];

export const DEFAULT_SUBSET = 20;

export const subsetCountOf = (ds, mode, n) =>
  mode === "all" ? ds.total : Math.max(1, Math.min(ds.total, Number(n) || 1));

/** Release id: the benchmark, the pinned release, the dataset and the subset size. */
export const releaseIdOf = (preset, pin, ds, count) =>
  [
    preset.idBase,
    preset.pins.find((p) => p.pin === pin)?.release,
    ds.part,
    count < ds.total ? count : null,
  ]
    .filter(Boolean)
    .join("-");

/** Splits of the locked release: test-only when upstream ships no train split. */
export const splitsOfImport = (ds, count) => {
  if (!ds.train) return { test: count };
  const test = Math.max(1, Math.round(count * 0.25));
  return { train: count - test, test };
};

/** The benchmark record a check and a locked release share. */
export const benchmarkOf = (preset, pin, ds, count) => {
  const ids = Array.from({ length: Math.min(4, count) }, (_, i) =>
    `${ds.id}-${[3, 11, 17, 24][i]}`,
  );
  const known = ids[Math.min(2, ids.length - 1)];
  /* Terminal-Bench's reference run times out on one task at our limit. */
  const off = preset.id === "terminal" && count > 1;
  return {
    name: preset.name,
    upstream: preset.upstream,
    pin,
    grader: preset.grader,
    licence: preset.licence,
    needsAccess: preset.needsAccess,
    ...(preset.note && { note: preset.note }),
    ...(count < ds.total && {
      subset: { tasks: count, of: ds.total, label: ds.unit },
    }),
    parity: {
      repeats: 3,
      reference: "the pinned reference agent",
      rows: ids.map((id) => ({
        task: id,
        upstream: id === known ? "fail" : "pass",
        hosted: id === known ? "fail" : "pass",
        known: id === known,
      })),
      matched: off ? count - 1 : count,
      total: count,
      knownFailures: 1,
      ...(off && {
        mismatch: {
          task: "sqlite-recover",
          why: "Timed out at 180 s · upstream allows 360 s",
          fix: {
            label: "Raise limit to match",
            done: "Limit raised to 360 s · all tasks match",
          },
        },
      }),
    },
  };
};
