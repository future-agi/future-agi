// The lines that start the downloaded files of a version (the server's
// `start`): unpack them into a folder of their own, install what they import,
// run them. A line that fails stops the next ones, so nothing is installed
// into the wrong folder. The install runs no scripts, and npm does not read a
// lock file of the entry, which could name other packages.
// Null when there is no command: the version names none, or its files need a
// checkout of Omega.
export function startSteps(name, version, start) {
  if (!start?.run) return null;
  const packages = start.packages || [];
  return [
    `mkdir ${name} && tar -xzf ${name}-${version}.tar.gz -C ${name} --strip-components=1 && cd ${name}`,
    ...(packages.length
      ? [`npm install --ignore-scripts --no-package-lock ${packages.map((one) => (/^[a-z]+$/.test(one) ? one : `"${one}"`)).join(" ")}`]
      : []),
    ...(start.chromium ? ["npx playwright install chromium"] : []),
    start.run,
  ].join(" &&\n");
}

const LIVE = /^\s+--live\s+([A-Za-z0-9][\w.:/@-]*)(?=\s|$)/;
const ARGS = /^\s+--\s+(.+)$/;

// `omega hub run <id>` with the options after the id, as the same run without
// the Omega command line. Null when an option has no such form.
export function runWithoutCli(run, options) {
  const live = LIVE.exec(options);
  const left = live ? options.slice(live[0].length) : options;
  const args = ARGS.exec(left);
  if (left.trim() && !args) return null;
  return `${live ? `OMEGA_LIVE_MODEL=${live[1]} ` : ""}${run}${args ? ` ${args[1]}` : ""}`;
}
