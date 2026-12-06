// The voice-call grid chunk. The lazy CallLogsGrid and the remembered-
// simulator preload both load it through here, so they fetch the same chunk.
const loadCallLogsGrid = () =>
  import("src/sections/agents/CallLogs/CallLogsGrid");

export default loadCallLogsGrid;
