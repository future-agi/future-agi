package server

import (
	"log/slog"
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/cluster"
)

// ClusterHandlers provides admin endpoints for cluster management.
type ClusterHandlers struct {
	manager     *cluster.Manager
	checkBearer adminBearerCheck
}

// NewClusterHandlers creates cluster admin handlers.
func NewClusterHandlers(manager *cluster.Manager, checkBearer adminBearerCheck) *ClusterHandlers {
	return &ClusterHandlers{
		manager:     manager,
		checkBearer: checkBearer,
	}
}

func (h *ClusterHandlers) requireAdmin(w http.ResponseWriter, r *http.Request) bool {
	configured, authorized := h.checkBearer(r.Header.Get("Authorization"))
	if !configured {
		slog.Warn("admin request denied: no admin token configured")
		http.Error(w, `{"error":"admin token not configured"}`, http.StatusForbidden)
		return false
	}
	if !authorized {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusUnauthorized)
		w.Write([]byte(`{"error":"unauthorized"}`))
		return false
	}
	return true
}

// ListNodes returns all active nodes in the cluster.
func (h *ClusterHandlers) ListNodes(w http.ResponseWriter, r *http.Request) {
	if !h.requireAdmin(w, r) {
		return
	}

	nodes := h.manager.ListNodes()

	writeJSON(w, http.StatusOK, map[string]interface{}{
		"node_id":    h.manager.NodeID(),
		"node_count": len(nodes),
		"nodes":      nodes,
	})
}
