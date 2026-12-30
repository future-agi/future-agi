import { useReadOnly } from "src/sections/common/Connect/useConnect";

/**
 * True for a Viewer, organization or workspace: the server refuses every
 * leaderboard write from them (LeaderboardsView.writable answers 403), so New,
 * Edit, Remove and Delete are not offered. An unknown role is left to the
 * server.
 */
export const useBoardReadOnly = () => useReadOnly();
