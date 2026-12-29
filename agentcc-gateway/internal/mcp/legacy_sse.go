package mcp

import (
	"bytes"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"time"

	"github.com/oklog/ulid/v2"
)

type legacySSESession struct {
	owner Principal
	ch    chan []byte
}

func samePrincipal(a, b Principal) bool {
	return a.Kind == b.Kind && a.KeyID == b.KeyID && a.UserID == b.UserID && a.OrgID == b.OrgID && a.ClientID == b.ClientID
}

// HandleLegacySSE serves the 2024-11-05 endpoint stream and announces its message URL.
func (s *Server) HandleLegacySSE(w http.ResponseWriter, r *http.Request) {
	r, ok := s.authenticateHTTP(w, admissionRoute(r))
	if !ok {
		return
	}
	defer releaseAdmissionIngress(r)
	id := ulid.Make().String()
	ch := make(chan []byte, 32)
	owner := principalOfRequest(r)
	s.sseMu.Lock()
	s.legacySSE[id] = &legacySSESession{owner: owner, ch: ch}
	s.sseMu.Unlock()
	defer func() { s.sseMu.Lock(); delete(s.legacySSE, id); close(ch); s.sseMu.Unlock() }()
	sw, err := NewSSEWriter(w, r, 25*time.Second)
	if err != nil {
		return
	}
	defer sw.Close()
	endpoint := strings.TrimSuffix(r.URL.Path, "/sse") + "/messages?session_id=" + id
	if sw.Event("", "endpoint", []byte(endpoint)) != nil {
		return
	}
	for {
		select {
		case raw := <-ch:
			if sw.Event("", "message", raw) != nil {
				return
			}
		case <-r.Context().Done():
			return
		case <-sw.Done():
			return
		}
	}
}

// HandleLegacyMessages accepts a JSON-RPC message and publishes its response to the SSE stream.
func (s *Server) HandleLegacyMessages(w http.ResponseWriter, r *http.Request) {
	r, ok := s.authenticateHTTP(w, admissionRoute(r))
	if !ok {
		return
	}
	defer releaseAdmissionIngress(r)
	id := r.URL.Query().Get("session_id")
	s.sseMu.RLock()
	sess := s.legacySSE[id]
	s.sseMu.RUnlock()
	if sess == nil || !samePrincipal(sess.owner, principalOfRequest(r)) {
		w.WriteHeader(http.StatusNotFound)
		return
	}
	body, err := io.ReadAll(io.LimitReader(r.Body, 1<<20))
	if err != nil {
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	var msg Message
	if err := json.Unmarshal(body, &msg); err != nil || msg.JSONRPC != "2.0" || msg.Method == "" {
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	clone := r.Clone(r.Context())
	clone.Header = r.Header.Clone()
	clone.Header.Set("MCP-Session-Id", id)
	rec := &legacyResponseWriter{header: make(http.Header)}
	s.dispatch(rec, clone, &msg)
	if raw := bytes.TrimSpace(rec.body.Bytes()); len(raw) > 0 {
		select {
		case sess.ch <- append([]byte(nil), raw...):
		default:
		}
	}
	w.WriteHeader(http.StatusAccepted)
}

type legacyResponseWriter struct {
	header http.Header
	body   bytes.Buffer
	status int
}

func (w *legacyResponseWriter) Header() http.Header { return w.header }
func (w *legacyResponseWriter) WriteHeader(code int) {
	if w.status == 0 {
		w.status = code
	}
}
func (w *legacyResponseWriter) Write(p []byte) (int, error) {
	if w.status == 0 {
		w.status = http.StatusOK
	}
	return w.body.Write(p)
}
