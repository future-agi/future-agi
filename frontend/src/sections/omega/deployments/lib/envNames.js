// The variable names a deployment cannot be given, with the rules EE applies
// (packages/server/src/workspace/project-deployments/variable-names.ts). The
// form checks them itself: a refusal that names a variable reaches the page
// without its words (shared/customerSafe.js).

export const ENV_NAME_PATTERN = /^[A-Za-z_][A-Za-z0-9_]*$/;

/** Set by the deployment itself, on every server, and counted in its size. */
export const COUNTED_ENV_NAMES = [
  "OMEGA_SERVE_TOKEN",
  "OMEGA_DEPLOY_NAME",
  "OMEGA_DEPLOY_REVISION",
  "OMEGA_RUN_EVENTS_URL",
  "OMEGA_RUN_EVENTS_KEY_ID",
  "OMEGA_RUN_EVENTS_SECRET_FILE",
  "OMEGA_RUN_EVENTS_SECRET",
  "OMEGA_DEPLOYMENT_STOPPED",
  "OMEGA_GATEWAY_BASE_URL",
  "OMEGA_GATEWAY_API_KEY",
  "OMEGA_DEPLOY_ID",
  "OMEGA_DEPLOY_ENV",
  "OMEGA_RUN_SOURCE",
  "OMEGA_RUN_CALLBACK_ORIGINS",
  "OMEGA_RUN_CALLBACK_SECRET_FILE",
  "OMEGA_RUN_CALLBACK_HEADERS_FILE",
];

/** All that EE refuses because the deployment sets them itself. */
export const RESERVED_ENV_NAMES = [
  ...COUNTED_ENV_NAMES,
  "OMEGA_DEPLOY_PUBLIC_ORIGIN",
  "OMEGA_PLATFORM_CREDENTIAL_DIGEST",
  "OMEGA_REVISION_CONTROL_DIGEST",
  "OMEGA_SERVE_RUN_SHARE",
  "OMEGA_HOSTED_POSTGRES_CA_PATH",
];

/**
 * Set only by a server that sends the traces to Observe itself. Any other takes
 * them from the person, so the form does too and explains a refusal.
 */
export const TRACE_ENV_NAMES = [
  "FI_BASE_URL",
  "FI_API_KEY",
  "FI_SECRET_KEY",
  "FI_PROJECT_NAME",
  "OMEGA_FI_CAPTURE_CONTENT",
];

/** They change how the container itself starts or connects. */
const SYSTEM_NAMES = new Set([
  "PATH",
  "HOME",
  "TMPDIR",
  "GODEBUG",
  "NODE_OPTIONS",
  "NODE_EXTRA_CA_CERTS",
  "NODE_PATH",
  "NODE_TLS_REJECT_UNAUTHORIZED",
  "PERL5OPT",
  "PERL5LIB",
  "RUBYOPT",
  "RUBYLIB",
  "JAVA_TOOL_OPTIONS",
  "_JAVA_OPTIONS",
  "GCONV_PATH",
  "ZDOTDIR",
  "BASH_ENV",
  "ENV",
  "PROMPT_COMMAND",
  "SHELLOPTS",
  "PS4",
  "IFS",
]);
const SYSTEM_PATTERN =
  /^(?:LD_|DYLD_|PYTHON|DOCKER_|SSL_CERT_|SSH_|XDG_)|_PROXY$/;

export function envNameProblem(name) {
  if (!ENV_NAME_PATTERN.test(name))
    return "Letters, digits and _ only, not starting with a digit.";
  if (RESERVED_ENV_NAMES.includes(name))
    return `${name} is set by the deployment itself.`;
  const upper = name.toUpperCase();
  if (SYSTEM_NAMES.has(upper) || SYSTEM_PATTERN.test(upper))
    return `${name} changes how the container itself runs, so a deployment cannot set it. Use another name.`;
  return null;
}
