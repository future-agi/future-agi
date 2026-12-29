package server

import (
	"bytes"
	"encoding/json"
	"io"
	"log/slog"
	"net/http"
	"os"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

const maxAdminModelDBBodyBytes = 32 << 20 // 32 MiB

// modelDBRefreshHandler handles POST /-/modeldb/refresh.
//
// It requires the admin bearer token and refreshes the runtime BYOK ModelDB
// pricing table atomically without restarting the gateway. Callers may supply:
//   - a LiteLLM pricing JSON object directly in the request body;
//   - a control envelope {"url": "https://..."} or {"file": "/path/to/litellm.json"};
//   - an empty body, which refreshes from AGENTCC_MODELDB_REFRESH_URL.
//
// Config overrides and managed catalog models are re-applied on top via
// RefreshModelDB(), and malformed payloads leave the live ModelDB untouched.
func (s *Server) modelDBRefreshHandler(w http.ResponseWriter, r *http.Request) {
	if !s.checkAdminAuth(w, r) {
		return
	}

	body, err := io.ReadAll(io.LimitReader(r.Body, maxAdminModelDBBodyBytes+1))
	if err != nil {
		models.WriteError(w, models.ErrBadRequest("invalid_body", "failed to read request body"))
		return
	}
	if len(body) > maxAdminModelDBBodyBytes {
		models.WriteError(w, models.ErrBadRequest("payload_too_large", "modeldb refresh payload too large"))
		return
	}

	trimmed := bytes.TrimSpace(body)
	var meta modeldb.RefreshMetadata

	switch {
	case len(trimmed) == 0:
		defaultURL := strings.TrimSpace(os.Getenv("AGENTCC_MODELDB_REFRESH_URL"))
		if defaultURL == "" {
			models.WriteError(w, models.ErrBadRequest("missing_source", "request body or AGENTCC_MODELDB_REFRESH_URL is required"))
			return
		}
		meta, err = modeldb.RefreshFromURL(r.Context(), defaultURL, s.modelDBHTTPClient)
	default:
		var env struct {
			URL  string `json:"url"`
			File string `json:"file"`
		}
		var top map[string]json.RawMessage
		if uErr := json.Unmarshal(trimmed, &top); uErr != nil {
			models.WriteError(w, models.ErrBadRequest("invalid_json", "modeldb refresh body must be valid JSON"))
			return
		}
		isControl := len(top) > 0 && len(top) <= 2
		for k := range top {
			if k != "url" && k != "file" {
				isControl = false
				break
			}
		}
		if isControl {
			_ = json.Unmarshal(trimmed, &env)
			switch {
			case strings.TrimSpace(env.URL) != "":
				meta, err = modeldb.RefreshFromURL(r.Context(), env.URL, s.modelDBHTTPClient)
			case strings.TrimSpace(env.File) != "":
				meta, err = modeldb.RefreshFromFile(env.File)
			default:
				models.WriteError(w, models.ErrBadRequest("missing_source", "specify a non-empty url, file, or LiteLLM JSON map"))
				return
			}
		} else {
			meta, err = modeldb.ApplyRuntimeLiteLLM(trimmed, "inline")
		}
	}

	if err != nil {
		slog.Warn("modeldb runtime refresh failed", "error", err)
		models.WriteError(w, models.ErrBadRequest("refresh_failed", err.Error()))
		return
	}

	if s.handlers.catalogue != nil {
		s.handlers.catalogue.UseRefreshed()
	}
	s.RefreshModelDB()
	total := meta.Loaded
	if db := s.handlers.ModelDB(); db != nil {
		total = db.Count()
	}

	slog.Info("modeldb runtime refresh completed", "source", meta.Source, "loaded", meta.Loaded, "total", total)
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	_ = json.NewEncoder(w).Encode(map[string]any{
		"status":       "refreshed",
		"source":       meta.Source,
		"loaded":       meta.Loaded,
		"previous":     meta.Previous,
		"total_models": total,
		"refreshed_at": meta.RefreshedAt,
	})
}
