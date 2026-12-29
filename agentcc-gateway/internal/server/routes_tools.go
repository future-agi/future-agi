package server

import (
	"encoding/json"
	"fmt"
	"log/slog"
	"net/http"
	"slices"
	"strconv"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/toolrouter"
)

// registerToolsRoutes registers the Gateway Virtual MCP / Enterprise Tool
// discovery, BM25-IDF dynamic search, and validated execution endpoints.
func (s *Server) registerToolsRoutes(router *Router) {
	router.Handle("GET", "/v1/tools", s.handleListTools)
	router.Handle("POST", "/v1/tools/search", s.handleSearchTools)
	router.Handle("POST", "/v1/tools/execute", s.handleExecuteTool)
}

// ownTools are the tools that r's caller can call on the MCP endpoint, and whether
// they could be read. A gateway without MCP has none.
func (s *Server) ownTools(r *http.Request) (own []toolrouter.OwnTool, known bool) {
	if s.mcp == nil {
		return nil, true
	}
	offered, err := s.mcp.OfferedTools(r)
	if err != nil {
		slog.Warn("tool catalog: the caller's own tools could not be read", "error", err)
		return nil, false
	}
	own = make([]toolrouter.OwnTool, 0, len(offered))
	for _, t := range offered {
		spec := toolrouter.ToolSpec{Name: t.Name, Title: t.Title, Description: t.Description}
		_ = json.Unmarshal(t.InputSchema, &spec.InputSchema)
		if a := t.Annotations; a != nil {
			on := func(hint *bool) bool { return hint != nil && *hint }
			spec.Annotations = toolrouter.ToolAnnotations{ReadOnlyHint: on(a.ReadOnlyHint), DestructiveHint: on(a.DestructiveHint), IdempotentHint: on(a.IdempotentHint), OpenWorldHint: on(a.OpenWorldHint)}
		}
		own = append(own, toolrouter.OwnTool{Name: t.Name, Server: t.ServerID, Spec: spec})
	}
	return own, true
}

func (s *Server) handleListTools(w http.ResponseWriter, r *http.Request) {
	cat, err := toolrouter.Default()
	if err != nil {
		models.WriteError(w, models.ErrInternal("tool catalog unavailable"))
		return
	}
	q := r.URL.Query()
	connector := strings.TrimSpace(q.Get("connector"))
	vertical := strings.TrimSpace(q.Get("vertical"))
	authScheme := strings.TrimSpace(q.Get("auth_scheme"))
	searchQuery := strings.TrimSpace(q.Get("q"))
	readOnly := q.Get("read_only") == "true"
	limit, _ := strconv.Atoi(q.Get("limit"))
	offset, _ := strconv.Atoi(q.Get("offset"))
	connLimit, _ := strconv.Atoi(q.Get("connectors_limit"))
	connOffset, _ := strconv.Atoi(q.Get("connectors_offset"))

	own, known := s.ownTools(r)
	items, total := cat.ListWithOwn(own, connector, vertical, readOnly, offset, limit)
	connectors, totalConnectorsMatched := cat.ListConnectors(vertical, authScheme, searchQuery, connOffset, connLimit)
	resp := map[string]interface{}{
		"object":                       "list",
		"version":                      cat.Bundle.Version,
		"connector_count":              cat.Bundle.ConnectorCount,
		"totalConnectors":              cat.Bundle.ConnectorCount,
		"verified_connector_count":     cat.VerifiedConnectorCount,
		"listed_connector_count":       cat.ListedConnectorCount,
		"unserved_rest_excluded_count": cat.UnservedRestExcludedCount,
		"native_api_connector_count":   cat.Bundle.NativeApiConnectorCount,
		"official_mcp_backed_count":    cat.Bundle.OfficialMcpBackedCount,
		"tool_count":                   cat.Bundle.ToolCount,
		"totalTools":                   cat.Bundle.ToolCount,
		"vertical_counts":              cat.Bundle.VerticalCounts,
		"verticalCounts":               cat.Bundle.VerticalCounts,
		"total_matched":                total,
		"total_connectors_matched":     totalConnectorsMatched,
		"own_tool_count":               len(own),
		"offset":                       offset,
		"data":                         items,
		"connectors":                   connectors,
	}
	if !known {
		resp["own_tools_unknown"] = true
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(resp)
}

func (s *Server) handleSearchTools(w http.ResponseWriter, r *http.Request) {
	cat, err := toolrouter.Default()
	if err != nil {
		models.WriteError(w, models.ErrInternal("tool catalog unavailable"))
		return
	}
	var req toolrouter.SearchRequest
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 1<<20)).Decode(&req); err != nil {
		models.WriteError(w, bodyReadRefusal(err, "invalid_json", "request body must be valid JSON"))
		return
	}
	if strings.TrimSpace(req.Query) == "" {
		models.WriteError(w, models.ErrBadRequest("missing_query", "field 'query' is required"))
		return
	}
	own, known := s.ownTools(r)
	resp := cat.SearchWithOwn(req, own)
	resp.OwnToolsUnknown = !known
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	json.NewEncoder(w).Encode(resp)
}

func (s *Server) handleExecuteTool(w http.ResponseWriter, r *http.Request) {
	cat, err := toolrouter.Default()
	if err != nil {
		models.WriteError(w, models.ErrInternal("tool catalog unavailable"))
		return
	}
	var req toolrouter.ExecuteRequest
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 1<<20)).Decode(&req); err != nil {
		models.WriteError(w, bodyReadRefusal(err, "invalid_json", "request body must be valid JSON"))
		return
	}
	if strings.TrimSpace(req.Tool) == "" {
		models.WriteError(w, models.ErrBadRequest("missing_tool", "field 'tool' is required"))
		return
	}
	resp := cat.ExecuteTool(req)
	status := http.StatusOK
	if !resp.OK {
		switch resp.Code {
		case "execution_not_supported":
			status = http.StatusNotImplemented
			if s.mcp != nil {
				resp.Error += ", or invoke tools via " + mcpEndpoint(s.cfg)
			}
		case "tool_not_found":
			status = http.StatusNotFound
			if own, _ := s.ownTools(r); slices.ContainsFunc(own, func(t toolrouter.OwnTool) bool { return t.Name == req.Tool }) {
				resp.Error = fmt.Sprintf("%q is a tool of your organization and not of the catalog; call it on %s", req.Tool, mcpEndpoint(s.cfg))
			}
		case "approval_denied":
			status = http.StatusForbidden
		default:
			status = http.StatusBadRequest
		}
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	json.NewEncoder(w).Encode(resp)
}
