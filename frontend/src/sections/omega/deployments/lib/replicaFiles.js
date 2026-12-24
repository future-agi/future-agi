const EACH_ITS_OWN =
  "Each replica has its own disk. For notes or files that all replicas must see, use a shared store or set the maximum to 1.";

/**
 * What to know about files before more than one replica may run; "" for one.
 * `replicaFiles` is what the server says, in a deployment's detail or beside
 * its limits: its `note` also tells how many files this agent has saved, once
 * that is known. An older server sends none.
 */
export function replicaFilesNote(maximum, replicaFiles) {
  if (!(maximum > 1)) return "";
  const said = replicaFiles?.note;
  return typeof said === "string" && said.trim() ? said : EACH_ITS_OWN;
}
