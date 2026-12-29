// UserEvalMetric has no description column. The instance note lives on the
// runtime config JSON (next to mapping and reason_column) and comes back as
// instance_description so it stays distinct from the template description.

export function readInstanceDescription(source) {
  if (!source || typeof source !== "object") return "";
  const candidates = [
    source.instance_description,
    source.instanceDescription,
    source.config?.description,
    source.storedBinding?.config?.description,
  ];
  for (const value of candidates) {
    if (typeof value === "string") return value;
  }
  return "";
}

export function displayEvalDescription(source) {
  const instanceDescription = readInstanceDescription(source);
  if (instanceDescription) return instanceDescription;
  return typeof source?.description === "string" ? source.description : "";
}

// Dataset bindings persist the note, including "" so an edit can clear it.
// Every other host omits the key so a blank field cannot land on its config.
export function configDescriptionField(description, enabled = true) {
  if (!enabled || typeof description !== "string") return {};
  return { description };
}
