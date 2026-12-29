package server

import (
	"github.com/futureagi/agentcc-gateway/internal/mcp"
)

// registerMCPLegacySSERoutes registers the 2024-11-05 HTTP+SSE endpoints.
func (s *Server) registerMCPLegacySSERoutes(router *Router) {
	if s.mcp == nil || s.cfg == nil || !s.cfg.MCP.Enabled {
		return
	}
	endpoint := mcpEndpoint(s.cfg)
	router.handleInspected("GET", endpoint+"/sse", "", s.mcp.HandleLegacySSE, RouteInspection{Auth: inspectionAuthMCP})
	router.handleInspected("POST", endpoint+"/messages", "", s.mcp.HandleLegacyMessages, RouteInspection{Auth: inspectionAuthMCP})
}

var _ = mcp.ProtocolVersion
