// Future AGI's Skills for the Console, host side (see embed/host-skills.js for
// the messages). The Console asks for the workspace's skills, or for one
// skill's SKILL.md, and this page reads them with the person's own session
// through the same client as /dashboard/skills. So the server decides what the
// person may see, and the frame never holds a Future AGI sign-in.
//
// The rules are the ones of every other child message: the frame's own window
// AND its expected origin, and nothing is read or answered until the frame
// holds its key. The Console may ask the moment its gate says ready, which is
// before this page has rendered the frame as connected, and "Run in Omega
// Console" lands exactly then. The newest ask of each kind that passed the
// checks is therefore remembered and answered once the frame is connected, as
// in use-host-workspaces.js. One from a frame that never gets a key is dropped.
import { useEffect, useRef } from "react";

import {
  readSkillFile,
  readSkillSummary,
  readSkillVersion,
  searchSkills,
} from "src/api/skills";
import { useOrganization } from "src/contexts/OrganizationContext";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import {
  SKILLS_MESSAGE,
  SKILLS_REFUSAL,
  readSkillReadRequest,
  readSkillsListRequest,
  servedSkillVersion,
  skillReadMessage,
  skillsListMessage,
  skillsRefusedMessage,
} from "src/sections/omega/embed/host-skills";

const FRAME_SELECTOR = '[data-testid="omega-embed-frame"]';
const INSTRUCTIONS_FILE = "SKILL.md";

const refusalFor = (error) => {
  const status = error?.statusCode ?? error?.response?.status;
  if (status === 403) return SKILLS_REFUSAL.notAllowed;
  if (status === 404) return SKILLS_REFUSAL.notFound;
  return SKILLS_REFUSAL.unavailable;
};

const listSkills = async ({ requestId, query, pageSize }, config) => {
  const { results, count } = await searchSkills(
    { page: 1, pageSize, ...(query ? { search: query } : {}) },
    config,
  );
  return skillsListMessage(requestId, { skills: results, total: count });
};

const readSkill = async ({ requestId, skillId }, { signal, headers }) => {
  const refused = (error) =>
    skillsRefusedMessage(SKILLS_MESSAGE.readResult, requestId, error);
  if (!skillId) return refused(SKILLS_REFUSAL.invalidRequest);
  const skill = await readSkillSummary(skillId, { signal, headers });
  const served = servedSkillVersion(skill);
  const { version } = served;
  if (version === null) return refused(SKILLS_REFUSAL.notPublished);
  const [{ text: content }, { fileCount }] = await Promise.all([
    readSkillFile(skillId, version, INSTRUCTIONS_FILE, signal, headers),
    readSkillVersion(skillId, version, { signal, headers }),
  ]);
  return skillReadMessage(requestId, { skill, served, content, fileCount });
};

const REQUESTS = new Map([
  [
    SKILLS_MESSAGE.list,
    {
      read: readSkillsListRequest,
      answer: listSkills,
      resultType: SKILLS_MESSAGE.listResult,
    },
  ],
  [
    SKILLS_MESSAGE.read,
    {
      read: readSkillReadRequest,
      answer: readSkill,
      resultType: SKILLS_MESSAGE.readResult,
    },
  ],
]);

/**
 * @param {object} options
 * @param {{ current: HTMLElement | null }} options.containerRef  wraps the frame
 * @param {string | null} options.expectedOrigin  the only origin the frame may speak from
 * @param {boolean} options.enabled  true once the frame holds its key
 * @param {Window} [options.hostWindow]
 */
export function useHostSkillsMessages({
  containerRef,
  expectedOrigin,
  enabled,
  hostWindow = window,
}) {
  const { currentOrganizationId } = useOrganization();
  const { currentWorkspaceId } = useWorkspace();
  const latest = useRef({});
  latest.current = { enabled, currentOrganizationId, currentWorkspaceId };
  const answerHeld = useRef(null);

  useEffect(() => {
    if (!expectedOrigin) return undefined;
    const held = new Map();
    const reads = new AbortController();
    const frameWindow = () =>
      containerRef.current?.querySelector(FRAME_SELECTOR)?.contentWindow ??
      null;

    const answer = async (type, request) => {
      const { answer: load, resultType } = REQUESTS.get(type);
      const { currentOrganizationId: org, currentWorkspaceId: workspace } =
        latest.current;
      const refused = (error) =>
        skillsRefusedMessage(resultType, request.requestId, error);
      let message;
      if (!org || !workspace) message = refused(SKILLS_REFUSAL.unavailable);
      else {
        try {
          message = await load(request, {
            signal: reads.signal,
            headers: { "X-Organization-Id": org, "X-Workspace-Id": workspace },
          });
        } catch (error) {
          message = refused(refusalFor(error));
        }
      }
      if (reads.signal.aborted) return;
      // Skills of a workspace the page has left are not shown in the next one.
      if (
        latest.current.currentOrganizationId !== org ||
        latest.current.currentWorkspaceId !== workspace
      )
        message = refused(SKILLS_REFUSAL.unavailable);
      frameWindow()?.postMessage(message, expectedOrigin);
    };

    const onMessage = (event) => {
      const { data } = event;
      if (!data || typeof data !== "object") return;
      const kind = REQUESTS.get(data.type);
      if (!kind) return;
      if (event.origin !== expectedOrigin) return;
      const target = frameWindow();
      if (!target || event.source !== target) return;
      const request = kind.read(data);
      if (!request) return;
      if (latest.current.enabled) answer(data.type, request);
      else held.set(data.type, request);
    };
    answerHeld.current = () => {
      const asks = [...held];
      held.clear();
      asks.forEach(([type, request]) => answer(type, request));
    };
    hostWindow.addEventListener("message", onMessage);
    return () => {
      hostWindow.removeEventListener("message", onMessage);
      answerHeld.current = null;
      reads.abort();
    };
  }, [containerRef, expectedOrigin, hostWindow]);

  // The frame is connected: answer what it asked for before.
  useEffect(() => {
    if (enabled) answerHeld.current?.();
  }, [enabled]);
}
