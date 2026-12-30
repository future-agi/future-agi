package mcp

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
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

const (
	maxLegacySSESessions       = 256
	maxLegacySSESessionsPerKey = 16
	maxLegacySSESessionsPerOrg = 64
)

type legacySSESession struct {
	owner        Principal
	keyBucket    string
	orgBucket    string
	ch           chan []byte
	done         chan struct{}
	mcpSessionID string
	doneOnce     sync.Once
}

// admitStream counts a GET stream of session against its key and its
// organization, each held to the limits of the legacy SSE sessions but counted
// apart from them. It returns the function that gives the place back, or the
// refusal. A caller that no key or person names counts by its session.
func (s *Server) admitStream(r *http.Request, session string) (release func(), refusal string) {
	owner := principalOfRequest(r)
	key := s.legacySSEKeyBucket(r, owner)
	if key == "" {
		key = "session:" + session
	}
	org := owner.OrgID
	s.sseMu.Lock()
	defer s.sseMu.Unlock()
	if s.streamsByKey[key] >= maxLegacySSESessionsPerKey {
		return nil, "too many concurrent SSE streams for this key"
	}
	if org != "" && s.streamsByOrg[org] >= maxLegacySSESessionsPerOrg {
		return nil, "too many concurrent SSE streams for this organization"
	}
	if s.streamsByKey == nil {
		s.streamsByKey, s.streamsByOrg = map[string]int{}, map[string]int{}
	}
	s.streamsByKey[key]++
	if org != "" {
		s.streamsByOrg[org]++
	}
	return func() {
		s.sseMu.Lock()
		defer s.sseMu.Unlock()
		giveBackStream(s.streamsByKey, key)
		giveBackStream(s.streamsByOrg, org)
	}, ""
}

func giveBackStream(open map[string]int, bucket string) {
	if open[bucket]--; open[bucket] <= 0 {
		delete(open, bucket)
	}
}

func (sess *legacySSESession) end() { sess.doneOnce.Do(func() { close(sess.done) }) }

func samePrincipal(a, b Principal) bool {
	return a.Kind == b.Kind && a.KeyID == b.KeyID && a.UserID == b.UserID && a.OrgID == b.OrgID && a.ClientID == b.ClientID
}

func (s *Server) legacySSEKeyBucket(r *http.Request, owner Principal) string {
	switch {
	case owner.KeyID != "":
		return "key:" + owner.KeyID
	case owner.UserID != "":
		return "user:" + owner.OrgID + "\x00" + owner.UserID + "\x00" + owner.ClientID
	case owner.ClientID != "":
		return "client:" + owner.OrgID + "\x00" + owner.ClientID
	}
	if s.keyAuth != nil {
		if raw := requestAPIKey(r); raw != "" {
			sum := sha256.Sum256([]byte("agentcc-mcp-session-key\x00" + raw))
			return "keyhash:" + hex.EncodeToString(sum[:])
		}
	}
	return ""
}

func (s *Server) registerLegacySSESession(id string, sess *legacySSESession, r *http.Request) (int, string, string) {
	keyBucket := s.legacySSEKeyBucket(r, sess.owner)
	orgBucket := sess.owner.OrgID
	s.sseMu.Lock()
	defer s.sseMu.Unlock()
	if s.legacySSE == nil {
		s.legacySSE = make(map[string]*legacySSESession)
	}
	if s.legacySSEByKey == nil {
		s.legacySSEByKey = make(map[string]int)
	}
	if s.legacySSEByOrg == nil {
		s.legacySSEByOrg = make(map[string]int)
	}
	if keyBucket != "" && s.legacySSEByKey[keyBucket] >= maxLegacySSESessionsPerKey {
		return http.StatusTooManyRequests, "sse_session_limit_exceeded", "too many concurrent SSE sessions for this key"
	}
	if orgBucket != "" && s.legacySSEByOrg[orgBucket] >= maxLegacySSESessionsPerOrg {
		return http.StatusTooManyRequests, "sse_session_limit_exceeded", "too many concurrent SSE sessions for this organization"
	}
	if len(s.legacySSE) >= maxLegacySSESessions {
		return http.StatusTooManyRequests, "sse_session_limit_exceeded", "too many concurrent SSE sessions"
	}
	sess.keyBucket = keyBucket
	sess.orgBucket = orgBucket
	s.legacySSE[id] = sess
	if keyBucket != "" {
		s.legacySSEByKey[keyBucket]++
	}
	if orgBucket != "" {
		s.legacySSEByOrg[orgBucket]++
	}
	return 0, "", ""
}

func (s *Server) removeLegacySSESessionLocked(id string, sess *legacySSESession) {
	current, ok := s.legacySSE[id]
	if !ok || (sess != nil && current != sess) {
		return
	}
	delete(s.legacySSE, id)
	if current.keyBucket != "" {
		if n := s.legacySSEByKey[current.keyBucket] - 1; n <= 0 {
			delete(s.legacySSEByKey, current.keyBucket)
		} else {
			s.legacySSEByKey[current.keyBucket] = n
		}
	}
	if current.orgBucket != "" {
		if n := s.legacySSEByOrg[current.orgBucket] - 1; n <= 0 {
			delete(s.legacySSEByOrg, current.orgBucket)
		} else {
			s.legacySSEByOrg[current.orgBucket] = n
		}
	}
	current.end()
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
	if status, code, msg := s.registerLegacySSESession(id, sess, r); status != 0 {
		writeHTTPRefusal(w, status, code, msg)
		return
	}
	defer func() {
		s.sseMu.Lock()
		s.removeLegacySSESessionLocked(id, sess)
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
		case <-r.Context().Done():
			writeHTTPRefusal(w, http.StatusGatewayTimeout, "sse_delivery_timeout", "request deadline exceeded while delivering response to SSE stream")
			return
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
