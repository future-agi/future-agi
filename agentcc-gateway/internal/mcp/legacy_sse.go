package mcp

import (
	"bytes"
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"sync"
	"time"

	"github.com/oklog/ulid/v2"

	"github.com/futureagi/agentcc-gateway/internal/mcp/contentbounds"
	"github.com/futureagi/agentcc-gateway/internal/mcp/contentpolicy"
	"github.com/futureagi/agentcc-gateway/internal/mcp/protocol"
)

const maxLegacySSESessions = 256

type legacySSESession struct {
	owner        Principal
	ch           chan []byte
	done         chan struct{}
	mcpSessionID string
	doneOnce     sync.Once
}

func (sess *legacySSESession) end() { sess.doneOnce.Do(func() { close(sess.done) }) }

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
	set := s.protocolSettings()
	if !protocol.OriginOK(r.Header.Get("Origin"), r.Host, set.AllowedOrigins, set.OwnHosts) {
		writeHTTPRefusal(w, http.StatusForbidden, "origin_not_allowed", "Origin is not allowed for this endpoint")
		return
	}
	id := ulid.Make().String()
	ch := make(chan []byte, 32)
	owner := principalOfRequest(r)
	sess := &legacySSESession{owner: owner, ch: ch, done: make(chan struct{})}
	s.sseMu.Lock()
	if len(s.legacySSE) >= maxLegacySSESessions {
		s.sseMu.Unlock()
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}
	s.legacySSE[id] = sess
	s.sseMu.Unlock()
	defer func() {
		s.sseMu.Lock()
		if current, ok := s.legacySSE[id]; ok && current == sess {
			delete(s.legacySSE, id)
			sess.end()
		}
		s.sseMu.Unlock()
	}()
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
		case <-sess.done:
			return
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
	set := s.protocolSettings()
	if !protocol.OriginOK(r.Header.Get("Origin"), r.Host, set.AllowedOrigins, set.OwnHosts) {
		writeHTTPRefusal(w, http.StatusForbidden, "origin_not_allowed", "Origin is not allowed for this endpoint")
		return
	}
	if !protocol.ContentTypeOK(r.Header) {
		writeHTTPRefusal(w, http.StatusUnsupportedMediaType, "unsupported_media_type", "Content-Type must be "+protocol.MediaJSON)
		return
	}
	id := r.URL.Query().Get("session_id")
	s.sseMu.RLock()
	sess := s.legacySSE[id]
	s.sseMu.RUnlock()
	if sess == nil || !samePrincipal(sess.owner, principalOfRequest(r)) {
		w.WriteHeader(http.StatusNotFound)
		return
	}
	clearDeadline, err := s.admissionBodyDeadline(w, r)
	if err != nil {
		writeAdmissionRefusal(w, err)
		return
	}
	maxBody := set.MaxBodyBytes
	if s.hostedAdmissionRequired() {
		maxBody = min(maxBody, 65536)
	}
	body, err := contentpolicy.ReadObject(r.Body, maxBody)
	clearDeadline()
	if err != nil {
		var bound *contentbounds.Error
		if errors.As(err, &bound) && bound.Code() == contentbounds.CodeReadBytes {
			w.WriteHeader(http.StatusRequestEntityTooLarge)
		} else {
			w.WriteHeader(http.StatusBadRequest)
		}
		return
	}
	var msg Message
	if perr := protocol.CheckEnvelope(body); perr != nil {
		writeJSONRPCError(w, nil, ErrCodeInvalidRequest, perr.Message)
		return
	}
	if err := json.Unmarshal(body, &msg); err != nil || msg.JSONRPC != "2.0" || msg.Method == "" {
		w.WriteHeader(http.StatusBadRequest)
		return
	}
	if msg.IsNotification() {
		w.WriteHeader(http.StatusAccepted)
		return
	}
	clone := r.Clone(r.Context())
	clone.Header = r.Header.Clone()
	s.sseMu.RLock()
	mcpSessionID := sess.mcpSessionID
	s.sseMu.RUnlock()
	if msg.Method == "initialize" {
		clone.Header.Del("MCP-Session-Id")
	} else if mcpSessionID != "" {
		clone.Header.Set("MCP-Session-Id", mcpSessionID)
	} else {
		clone.Header.Del("MCP-Session-Id")
	}
	rec := &legacyResponseWriter{header: make(http.Header)}
	if s.hostedAdmissionRequired() {
		s.handleAdmittedPost(rec, clone, &msg)
	} else {
		if s.refuseUnservedVirtualServer(rec, clone, &msg) {
			// refusal is already encoded in rec
		} else {
			s.dispatch(rec, clone, &msg)
		}
	}
	if msg.Method == "initialize" {
		if token := rec.header.Get("Mcp-Session-Id"); token != "" {
			s.sseMu.Lock()
			if current, ok := s.legacySSE[id]; ok && current == sess {
				current.mcpSessionID = token
			}
			s.sseMu.Unlock()
		}
	}
	if raw := bytes.TrimSpace(rec.body.Bytes()); len(raw) > 0 {
		select {
		case sess.ch <- append([]byte(nil), raw...):
		case <-sess.done:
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
