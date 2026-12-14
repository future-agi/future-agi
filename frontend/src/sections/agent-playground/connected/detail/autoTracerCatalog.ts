export type AutoTracerLanguage =
  | "python"
  | "node"
  | "java"
  | "go"
  | "dotnet"
  | "ruby";

export interface AutoTracerLanguageOption {
  value: AutoTracerLanguage;
  label: string;
}

export interface AutoTracerSnippets {
  install: string;
  installNote: string;
  keys: string;
  start: string;
  startTitle: string;
  startNote: string;
}

/** useSdkUrls(): this install's API and optional collector, off production Cloud. */
export interface SdkUrls {
  apiUrl: string;
  tracesUrl?: string | null;
}

export interface ProjectLinkConflict {
  code: "project_already_linked";
  linkedAgent: { id: string; name: string } | null;
  activePoller: boolean;
  message: string;
}

export interface TracingProjectSelection {
  mode: "create" | "existing" | "none";
  projectId?: string | null;
  projectName?: string;
  existingName?: string;
}

export interface LinkedAgentSummary {
  id: string;
  name: string;
}

export interface ObserveProjectOption {
  id: string;
  name: string;
  linkedAgent?: LinkedAgentSummary | null;
}

export interface RawObserveProject {
  id?: string | number | null;
  name?: string | null;
  linked_agent?: { id?: string | null; name?: string | null } | null;
}

export const OBSERVE_PROJECT_GROUP_CURRENT = "Current project";
export const OBSERVE_PROJECT_GROUP_UNLINKED = "No agent yet";
export const OBSERVE_PROJECT_GROUP_OTHER =
  "Traces another agent — taking one moves it here, and that agent needs a new one";

export function observeProjectGroupRank(
  option: ObserveProjectOption,
  currentAgentId?: string | null,
): number {
  if (!option.linkedAgent) return 1;
  if (currentAgentId && option.linkedAgent.id === currentAgentId) return 0;
  return 2;
}

export function observeProjectGroupLabel(
  option: ObserveProjectOption,
  currentAgentId?: string | null,
): string {
  const rank = observeProjectGroupRank(option, currentAgentId);
  if (rank === 0) return OBSERVE_PROJECT_GROUP_CURRENT;
  if (rank === 1) return OBSERVE_PROJECT_GROUP_UNLINKED;
  return OBSERVE_PROJECT_GROUP_OTHER;
}

/**
 * Map raw Observe project rows into sorted picker options (current agent first,
 * then unlinked projects alphabetically, then projects owned by other agents).
 */
export function mapObserveProjectOptions(
  rows: RawObserveProject[] | undefined,
  currentAgentId?: string | null,
): ObserveProjectOption[] {
  const mapped: ObserveProjectOption[] = (rows ?? [])
    .filter((p) => p?.id != null)
    .map((p) => ({
      id: String(p.id),
      name: String(p.name || p.id),
      linkedAgent:
        p.linked_agent && p.linked_agent.id
          ? {
              id: String(p.linked_agent.id),
              name: String(p.linked_agent.name || "another agent"),
            }
          : null,
    }));

  // MUI Autocomplete requires options to be sorted by group to avoid duplicate group headers.
  return mapped.sort((a, b) => {
    const rankDiff =
      observeProjectGroupRank(a, currentAgentId) -
      observeProjectGroupRank(b, currentAgentId);
    if (rankDiff !== 0) return rankDiff;
    return a.name.localeCompare(b.name);
  });
}

export const AUTO_TRACER_LANGUAGES: AutoTracerLanguageOption[] = [
  { value: "python", label: "Python" },
  { value: "node", label: "Node.js" },
  { value: "java", label: "Java" },
  { value: "go", label: "Go" },
  { value: "dotnet", label: ".NET" },
  { value: "ruby", label: "Ruby" },
];

export const TRACEAI_DOCS_URL = "https://docs.futureagi.com/docs/observe";

export const MOVE_PROJECT_WARNING =
  "Taking one moves it here, and that agent needs a new one.";

export const PROJECT_KEPT_ON_RECONNECT =
  "This agent is already connected. Its tracing project wasn't changed.";

const DEFAULT_SLUG = "agent";
const MAX_SLUG_LENGTH = 245;

/**
 * Turn an agent name into the default tracing project slug.
 * Mirrors backend slugify (`re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:245] or "agent"`).
 */
export function observeSlugOf(name?: string | null): string {
  const normalized = String(name || "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, MAX_SLUG_LENGTH)
    .replace(/-+$/, "");
  return normalized || DEFAULT_SLUG;
}

/**
 * Pick the first untaken `<slug>`, `<slug>-2`, `<slug>-3`, ... against known project names.
 */
export function nextAvailableSlug(
  name: string | null | undefined,
  existingNames: Iterable<string> = [],
): string {
  const base = observeSlugOf(name);
  const taken = new Set<string>();
  for (const item of existingNames) {
    if (item) taken.add(String(item).trim().toLowerCase());
  }
  if (!taken.has(base)) return base;
  for (let suffix = 2; suffix < 1000; suffix += 1) {
    const candidate = `${base}-${suffix}`;
    if (!taken.has(candidate)) return candidate;
  }
  return `${base}-${Date.now()}`;
}

export function defaultAutoTracerLanguage(
  entry?: string | null,
): AutoTracerLanguage {
  const file = String(entry || "").split(":")[0];
  if (/\.(ts|tsx|js|jsx|mjs|cjs)$/i.test(file)) return "node";
  if (/\.java$/i.test(file)) return "java";
  if (/\.go$/i.test(file)) return "go";
  if (/\.(cs|fs|csproj)$/i.test(file)) return "dotnet";
  if (/\.rb$/i.test(file)) return "ruby";
  return "python";
}

const SAFE_SHELL_TOKEN = /^[a-zA-Z0-9._/@:+][a-zA-Z0-9._/@:+-]*$/;

function sanitizeSingleLine(value: string): string {
  // Remove ASCII control chars (0x00-0x1F, 0x7F) to prevent line breaks or terminal injection.
  return Array.from(value)
    .filter((ch) => {
      const code = ch.charCodeAt(0);
      return code >= 0x20 && code !== 0x7f;
    })
    .join("")
    .trim();
}

/**
 * POSIX single-quote escaping (equivalent to Python's shlex.quote for values).
 * Always wraps in single quotes so $, `, ", \, ;, |, spaces are inert.
 */
export function posixSingleQuote(value: string): string {
  return `'${value.replace(/'/g, "'\\''")}'`;
}

/**
 * Quote a shell token only when it contains non-trivial characters.
 */
export function shellQuote(value: string): string {
  if (!value) return "''";
  return SAFE_SHELL_TOKEN.test(value) ? value : posixSingleQuote(value);
}

/**
 * The FI_BASE_URL / FI_TRACES_URL exports for this install. traceAI defaults to
 * Future AGI Cloud, so off it the keys block names the install's API and trace
 * collector; on Cloud (`sdkUrls` null) it names neither.
 */
function sdkUrlExports(sdkUrls?: SdkUrls | null): string[] {
  if (!sdkUrls) return [];
  const apiUrl = sanitizeSingleLine(sdkUrls.apiUrl || "");
  if (!apiUrl) return [];
  const exports = [`export FI_BASE_URL=${posixSingleQuote(apiUrl)}`];
  const tracesUrl = sanitizeSingleLine(sdkUrls.tracesUrl || "");
  if (tracesUrl) {
    exports.push(`export FI_TRACES_URL=${posixSingleQuote(tracesUrl)}`);
  }
  return exports;
}

/**
 * Verified real traceAI auto-tracer commands across all 6 supported languages.
 */
export function autoTracerSnippets({
  language = "python",
  project = "my-agent",
  instrumentorPackage = "",
  instrumentorPackages = [],
  entry = "",
  sdkUrls = null,
}: {
  language?: AutoTracerLanguage;
  project?: string;
  instrumentorPackage?: string;
  instrumentorPackages?: string[];
  entry?: string;
  sdkUrls?: SdkUrls | null;
} = {}): AutoTracerSnippets {
  const safeProject = sanitizeSingleLine(project) || "my-agent";
  const keys = [
    "export FI_API_KEY='your-api-key'",
    "export FI_SECRET_KEY='your-secret-key'",
    `export FI_PROJECT_NAME=${posixSingleQuote(safeProject)}`,
    ...sdkUrlExports(sdkUrls),
  ].join("\n");
  const entryFile = sanitizeSingleLine(String(entry || "").split(":")[0]);

  switch (language) {
    case "node": {
      const directTarget = /\.(ts|tsx|js|jsx|mjs|cjs)$/i.test(entryFile)
        ? shellQuote(entryFile)
        : "app.mjs";
      return {
        install: "npm install @traceai/auto",
        installNote: "Run it in the agent's folder. Node.js 20.6 or later.",
        keys,
        start: 'NODE_OPTIONS="--require @traceai/auto/register" npm start',
        startTitle: "Start the agent with it",
        startNote: `Keeps your start command across Node versions. Or preload it yourself: node --import @traceai/auto/register ${directTarget}`,
      };
    }
    case "java":
      return {
        install:
          'curl -fLO "https://repo1.maven.org/maven2/com/futureagi/traceai-javaagent/1.4.1/traceai-javaagent-1.4.1.jar"',
        installNote:
          "One self-contained jar from Maven Central. Java 17 or later.",
        keys,
        start: "java -javaagent:traceai-javaagent-1.4.1.jar -jar app.jar",
        startTitle: "Start the agent with it",
        startNote:
          "Add the -javaagent flag to the command that starts the agent.",
      };
    case "go":
      return {
        install: "go get github.com/future-agi/traceAI/go/auto@v0.2.0",
        installNote: "Go 1.26 or later.",
        keys,
        start: 'import _ "github.com/future-agi/traceAI/go/auto"',
        startTitle: "Add one import",
        startNote:
          "Add this one import anywhere in the program, then rebuild. Go has no start flag.",
      };
    case "dotnet":
      return {
        install:
          "git clone https://github.com/future-agi/traceAI.git && cd traceAI\ndotnet publish csharp/src/TraceAI.AutoInstrumentation/TraceAI.AutoInstrumentation.csproj -c Release -o traceai-auto",
        installNote:
          "Built from the future-agi/traceAI repository until it's on NuGet. .NET 8 or .NET 10.",
        keys,
        start:
          'DOTNET_STARTUP_HOOKS="$PWD/traceai-auto/TraceAI.AutoInstrumentation.dll" dotnet YourAgent.dll',
        startTitle: "Start the agent with it",
        startNote:
          "Set it on the agent's start command only, not exported globally in your shell.",
      };
    case "ruby":
      return {
        install:
          "gem 'traceai-auto', path: '/path/to/traceAI/ruby', require: false",
        installNote:
          "Clone https://github.com/future-agi/traceAI and add this to your Gemfile (require: false is required) until it's on RubyGems. Ruby 3.2 or later.",
        keys,
        start:
          'RUBYOPT="${RUBYOPT:+$RUBYOPT }-rtraceai/auto" bundle exec ruby app.rb',
        startTitle: "Start the agent with it",
        startNote: "Keep any RUBYOPT you already set.",
      };
    case "python":
    default: {
      const packages = Array.from(
        new Set(
          [
            ...(Array.isArray(instrumentorPackages)
              ? instrumentorPackages
              : []),
            instrumentorPackage,
          ]
            .map((item) => sanitizeSingleLine(String(item || "")))
            .filter(Boolean),
        ),
      );
      // 1.5.0 is the first to read FI_TRACES_URL: older SDKs send spans to
      // FI_BASE_URL, the API, where they are dropped. -U lifts an old install.
      const sdk = 'pip install -U "fi-instrumentation-otel>=1.5.0"';
      const install =
        packages.length > 0
          ? `${sdk} ${packages.map(shellQuote).join(" ")}`
          : sdk;
      const script = /\.py$/i.test(entryFile)
        ? shellQuote(entryFile)
        : "app.py";
      return {
        install,
        installNote:
          packages.length > 0
            ? "Core auto-tracer and detected framework packages. Or run fi-instrument bootstrap --install. Python 3.10 or later."
            : "Core auto-tracer package. Also add the traceAI package for your framework, or run fi-instrument bootstrap --install. Python 3.10 or later.",
        keys,
        start: `fi-instrument python ${script}`,
        startTitle: "Start the agent with it",
        startNote:
          "Anything after fi-instrument runs as given, e.g. fi-instrument uvicorn main:app. Or keep your command and set FI_AUTO_INSTRUMENT=true.",
      };
    }
  }
}

export function codingAgentPrompt({
  project,
  snippets,
  sdkUrls = null,
}: {
  project: string;
  snippets: AutoTracerSnippets;
  sdkUrls?: SdkUrls | null;
}): string {
  const safeProject = sanitizeSingleLine(project) || "my-agent";
  const literalProject = JSON.stringify(safeProject);
  const apiUrl = sdkUrls ? sanitizeSingleLine(sdkUrls.apiUrl || "") : "";
  const tracesUrl = sdkUrls ? sanitizeSingleLine(sdkUrls.tracesUrl || "") : "";
  // traceAI defaults to Future AGI Cloud: off it, name this install's URLs.
  const urls = apiUrl
    ? tracesUrl
      ? ` Set FI_BASE_URL to ${JSON.stringify(apiUrl)} and FI_TRACES_URL to ${JSON.stringify(tracesUrl)}, this Future AGI install's API and trace collector.`
      : ` Set FI_BASE_URL to ${JSON.stringify(apiUrl)}, this Future AGI install's API URL.`
    : "";
  return [
    `Turn on Future AGI tracing for this agent with the traceAI auto tracer so calls land in the tracing project named ${literalProject}. Add no tracing code.`,
    "",
    `1. Install: ${snippets.install}`,
    `2. Read FI_API_KEY and FI_SECRET_KEY from the environment where the agent runs, and set FI_PROJECT_NAME to ${literalProject}.${urls} Never commit keys to the repository.`,
    "3. Start the agent through the auto tracer (Dockerfile, Procfile, package.json scripts, or deploy config):",
    "",
    snippets.start,
    "",
    "Run the agent once so its first trace arrives.",
  ].join("\n");
}

export function isCodeAgentKind(
  agentKind?: string | null,
  source?: string | null,
): boolean {
  return agentKind === "source" || source === "github" || source === "archive";
}

export function isHostedPollingSource(
  source?: string | null,
  provider?: string | null,
): boolean {
  const key = source || provider || "";
  return key === "vapi" || key === "retell" || key === "retell_chat";
}

export function isEndpointOrPhoneAgent(
  agentKind?: string | null,
  source?: string | null,
  provider?: string | null,
): boolean {
  if (isCodeAgentKind(agentKind, source)) return false;
  if (isHostedPollingSource(source, provider)) return false;
  return (
    agentKind === "endpoint" ||
    source === "phone" ||
    source === "livekit" ||
    provider === "others" ||
    provider === "livekit_bridge" ||
    provider === "livekit"
  );
}

/**
 * Honest simulation traces disclosure (product decision #4):
 * - Code agents run in isolated simulation projects.
 * - Endpoint and phone-number agents receive live simulated calls, so those traces land in the agent's tracing project too.
 */
export function simulationTracesCopy({
  agentKind,
  source,
  provider,
  projectName,
}: {
  agentKind?: string | null;
  source?: string | null;
  provider?: string | null;
  projectName?: string | null;
}): string {
  if (isEndpointOrPhoneAgent(agentKind, source, provider)) {
    const target = projectName?.trim() || "its tracing project";
    return `Our simulated calls reach its live deployment, so they show up in ${target} too.`;
  }
  return "Simulation runs aren't sent here; each keeps its own traces.";
}

/**
 * Parse a 409 project_already_linked conflict from either the axios interceptor
 * customError or raw AxiosError response.
 */
export function parseProjectLinkConflict(
  error: unknown,
): ProjectLinkConflict | null {
  if (!error || typeof error !== "object") return null;
  const err = error as Record<string, unknown>;
  const response = err.response as Record<string, unknown> | undefined;
  const status =
    (typeof err.statusCode === "number" ? err.statusCode : null) ??
    (typeof response?.status === "number" ? response.status : null);
  const body = (
    response?.data && typeof response.data === "object" ? response.data : err
  ) as Record<string, unknown>;
  const details =
    body.details && typeof body.details === "object"
      ? (body.details as Record<string, unknown>)
      : null;

  const code = body.code ?? details?.code;
  if (status !== 409 && code !== "project_already_linked") return null;
  if (code !== "project_already_linked") return null;

  const rawAgent = (body.linked_agent ?? details?.linked_agent) as
    | Record<string, unknown>
    | undefined;
  const linkedAgent =
    rawAgent && typeof rawAgent === "object" && rawAgent.id
      ? {
          id: String(rawAgent.id),
          name: String(rawAgent.name || "another agent"),
        }
      : null;
  const activePoller = Boolean(body.active_poller ?? details?.active_poller);
  const ownerName = linkedAgent?.name || "another agent";
  const fallbackMessage = activePoller
    ? `${ownerName} is actively pulling calls into this tracing project. Turn off observability on ${ownerName} before moving it.`
    : `${ownerName} already uses this tracing project — taking one moves it here, and that agent needs a new one.`;

  return {
    code: "project_already_linked",
    linkedAgent,
    activePoller,
    message:
      typeof body.message === "string" && body.message.trim()
        ? body.message
        : fallbackMessage,
  };
}

/**
 * Convert a connect-flow TracingProjectSelection into the backend's flat optional fields.
 */
export function tracingProjectRequestFields(
  selection: TracingProjectSelection | null | undefined,
  { confirmMove = false }: { confirmMove?: boolean } = {},
): Record<string, unknown> {
  if (!selection) {
    return { reserve_project: true };
  }
  if (selection.mode === "none") return {};
  if (selection.mode === "existing") {
    if (!selection.projectId) return {};
    return {
      production_project_id: selection.projectId,
      ...(confirmMove ? { confirm_move: true } : {}),
    };
  }
  const customName = selection.projectName?.trim();
  return {
    ...(customName ? { production_project_name: customName } : {}),
    reserve_project: true,
  };
}
