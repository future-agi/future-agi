# Gateway guardrails

Guardrails are the checks the AI Gateway runs on requests and responses
(PII detection, secret detection and the like). You manage them on the
**Guardrails** page of the AI Gateway. Each change is saved as a new version
of your organization's gateway config.

## Restore an earlier guardrail setting

To bring back the guardrails as they were before a change, activate the
config version that had them. You need the organization role Owner or Admin.

1. In the AI Gateway sidebar, open **Gateway settings**, then the
   **Org config** tab.
2. Choose **View history**. **Config history** lists the newest 20 versions;
   **Load older versions** adds the next ones. The one in use is marked
   **Active**. **View** shows what a version holds.
3. On the version you want back, choose **Activate**.
4. The confirm, **Activate vN (replaces vM)**, lists what changes against the
   active version. Choose **Activate vN**.

That version becomes the active one again; no new version is created. Its
guardrails come back exactly as they were, and so does the rest of the
organization config that version holds, so check the list in the confirm
before you activate.

If the earlier version had daily caps on and the active one does not, the
confirm is **Restore version N?** instead. This release cannot turn daily caps
on, so **Restore with caps off** saves that version with daily caps off as a
new version and activates it.
