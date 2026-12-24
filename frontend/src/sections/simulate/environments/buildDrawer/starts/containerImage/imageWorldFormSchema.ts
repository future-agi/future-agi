import { z } from "zod";
import { CONTAINER_IMAGE_RUNTIMES } from "src/api/simulate-environments/containerImageWorlds";
import { hasTagOnly } from "../containerImageUtils";

const DIGEST_PINNED_RE = /^[^\s@]+@sha256:[0-9a-f]{64}$/;
const UPPERCASE_DIGEST_RE = /^[^\s@]+@sha256:[0-9a-fA-F]{64}$/;
const TAGGED_IMAGE_RE =
  /^(?:[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?(?::[0-9]{1,5})?\/)?[a-z0-9]+(?:[._-][a-z0-9]+)*(?:\/[a-z0-9]+(?:[._-][a-z0-9]+)*)*:[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$/;
const WORLD_SLUG_RE = /^[a-z][a-z0-9_]*$/;

export const isTaggedImage = (imageRef: string) => {
  const trimmed = imageRef.trim();
  return hasTagOnly(trimmed) && TAGGED_IMAGE_RE.test(trimmed);
};

// Turns Inspect off, but an empty field isn't called wrong, so it is never shown.
const BLANK_IMAGE = "Enter an image reference.";

/** What is wrong with an image reference: `BLANK_IMAGE` when it is empty, null when nothing is. */
function imageRefProblem(imageRef: string): string | null {
  const trimmed = imageRef.trim();
  if (!trimmed) return BLANK_IMAGE;
  if (DIGEST_PINNED_RE.test(trimmed) || isTaggedImage(trimmed)) return null;
  return UPPERCASE_DIGEST_RE.test(trimmed)
    ? "Digest must use lowercase hex characters (sha256:…)"
    : "Enter a digest-pinned image reference (ghcr.io/acme/returns-desk@sha256:…) or a tagged reference (ghcr.io/acme/returns-desk:v1.2).";
}

/** What is wrong with a world name, or null. A blank one takes the repository's name. */
function worldNameProblem(name: string): string | null {
  const trimmed = name.trim();
  if (!trimmed || WORLD_SLUG_RE.test(trimmed)) return null;
  return "Use lowercase letters, numbers, and underscores, starting with a letter (e.g. returns_desk).";
}

const checkedBy = (problemOf: (value: string) => string | null) =>
  z.string().superRefine((value, ctx) => {
    const message = problemOf(value);
    if (message !== null) ctx.addIssue({ code: "custom", message });
  });

export const imageWorldFormSchema = z.object({
  imageRef: checkedBy(imageRefProblem),
  runtime: z.string(),
  worldName: checkedBy(worldNameProblem),
  registryUsername: z.string(),
  registryToken: z.string(),
  suppliedOpenapi: z.string(),
  suppliedSchemaSql: z.string(),
  suppliedMcpTools: z.string(),
});

export type ImageWorldFormValues = z.infer<typeof imageWorldFormSchema>;

const checkedFields = imageWorldFormSchema.pick({
  imageRef: true,
  worldName: true,
});

export type ImageFormErrors = Partial<
  Record<keyof z.infer<typeof checkedFields>, string>
>;

/**
 * Whether the image can be inspected, and the message under each wrong field.
 * Called as either field changes: a resolver answers a moment later, so the
 * messages and the buttons would trail the typing.
 */
export function checkImageForm(values: z.infer<typeof checkedFields>) {
  const { success, error } = checkedFields.safeParse(values);
  const errors: ImageFormErrors = Object.fromEntries(
    (error?.issues ?? [])
      .filter(({ message }) => message !== BLANK_IMAGE)
      .map(({ path, message }) => [path[0], message]),
  );
  return { valid: success, errors };
}

export const BLANK_IMAGE_WORLD_FORM: ImageWorldFormValues = {
  imageRef: "",
  runtime: CONTAINER_IMAGE_RUNTIMES[0].id,
  worldName: "",
  registryUsername: "",
  registryToken: "",
  suppliedOpenapi: "",
  suppliedSchemaSql: "",
  suppliedMcpTools: "",
};

export const knownRuntime = (candidate?: string | null) =>
  CONTAINER_IMAGE_RUNTIMES.find((runtime) => runtime.id === candidate)?.id ??
  CONTAINER_IMAGE_RUNTIMES[0].id;

const unlessBlank = (text: string) => (text.trim() ? text : undefined);

export function buildInspectRequest(values: ImageWorldFormValues) {
  const token = values.registryToken.trim();
  return {
    image_ref: values.imageRef.trim(),
    runtime: values.runtime,
    name: values.worldName.trim() || undefined,
    registry_auth: token
      ? { username: values.registryUsername.trim(), token }
      : undefined,
    openapi_spec: unlessBlank(values.suppliedOpenapi),
    schema_sql: unlessBlank(values.suppliedSchemaSql),
    mcp_tools: unlessBlank(values.suppliedMcpTools),
  };
}
