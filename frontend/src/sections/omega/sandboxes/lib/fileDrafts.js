import { useMemo } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import { readSessionWorkspace } from "src/contexts/WorkspaceContext";

import { useScope } from "../api/queries";
import { personId } from "./person";

/**
 * Text typed in a sandbox's file editor and not saved yet, kept per file until
 * it is saved or discarded. It lives in the page's memory next to the data
 * read from the server (never in the browser's storage, a file may hold a
 * secret), so another file, another tab or another page of the app doesn't
 * lose it. It belongs to the person who is signed in, and signing out clears it
 * with everything else. While any is left, the browser asks before the window is
 * closed or reloaded.
 *
 * One draft is { text, base, crlf, sent }: what was typed, the content it was
 * typed over (null for a file that isn't there yet), whether the file's lines
 * end in \r\n, and the text of a save that is on its way.
 */
const ROOT = "omega-sandbox-drafts";
// A Map, because a file may be named like something every object has.
const NONE = new Map();
const keyOf = (scope, person, sandboxId) => [ROOT, scope, person, sandboxId];

const guarded = new WeakSet();

/**
 * Unsaved text in the workspace this tab works in. Switching to another
 * workspace or company moves the tab there first and loads the page after
 * that: a "Stay" then would leave the old page on the new workspace, where
 * nothing of it can be saved, so that switch is not held up.
 */
const anyDraft = (queryClient) =>
  queryClient
    .getQueriesData({
      queryKey: [ROOT, readSessionWorkspace().id ?? "none", personId()],
    })
    .some(([, drafts]) => drafts?.size > 0);

/** One listener per app, which looks for drafts at the moment of leaving. */
function askBeforeClosing(queryClient) {
  if (guarded.has(queryClient)) return;
  guarded.add(queryClient);
  window.addEventListener("beforeunload", (event) => {
    // A reload that fetches a new version of the app is not held up.
    if (window.__RELOADING_FOR_VITE_PRELOAD_ERROR) return;
    if (!anyDraft(queryClient)) return;
    event.preventDefault();
    event.returnValue = "";
  });
}

const paths = (drafts) => [...drafts.keys()];
export const isUnder = (path, folder) =>
  path === folder || path.startsWith(`${folder}/`);

/** The files of a sandbox with unsaved text, the one typed in last at the end. */
export function useDraftPaths(sandboxId) {
  const scope = useScope();
  const { data } = useQuery({
    queryKey: keyOf(scope, personId(), sandboxId),
    queryFn: () => NONE,
    enabled: false,
    initialData: NONE,
    staleTime: Infinity,
    gcTime: Infinity,
    // Typing changes a draft, not this list, so the page isn't drawn again.
    select: paths,
  });
  return data;
}

/** Read and change the drafts of a sandbox; using this redraws nothing. */
export function useFileDrafts(sandboxId) {
  const scope = useScope();
  const person = personId();
  const queryClient = useQueryClient();
  return useMemo(() => {
    const key = keyOf(scope, person, sandboxId);
    const all = () => queryClient.getQueryData(key) ?? NONE;
    const set = (entries) => queryClient.setQueryData(key, new Map(entries));
    return {
      read: (path) => all().get(path) ?? null,
      /** Whether a file of this name, or in this folder, has unsaved text. */
      has: (path) => paths(all()).some((own) => isUnder(own, path)),
      keep(path, draft) {
        askBeforeClosing(queryClient);
        const others = [...all()].filter(([own]) => own !== path);
        set([...others, [path, draft]]);
      },
      /** Forget the draft of this one file. */
      drop(path) {
        if (all().has(path)) set([...all()].filter(([own]) => own !== path));
      },
      /** A file or folder was deleted: so are its drafts. */
      dropUnder(path) {
        if (paths(all()).some((own) => isUnder(own, path)))
          set([...all()].filter(([own]) => !isUnder(own, path)));
      },
      /** A file or folder was renamed or moved: its drafts go with it. */
      move(from, to) {
        if (paths(all()).some((own) => isUnder(own, from)))
          set(
            [...all()].map(([own, draft]) => [
              isUnder(own, from) ? `${to}${own.slice(from.length)}` : own,
              draft,
            ]),
          );
      },
      clear() {
        if (all().size > 0) set([]);
      },
    };
  }, [queryClient, scope, person, sandboxId]);
}
