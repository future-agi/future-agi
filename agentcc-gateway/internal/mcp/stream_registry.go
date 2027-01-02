package mcp

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"slices"
	"sync"
	"time"
)

// Server-initiated messages on legacy sessions (tools/list_changed today,
// elicitation from the translation step) are published per session: each is appended to the
// session's event log, which gives it its event id, and handed to exactly one
// of the GET streams this process holds for the session (the spec forbids
// sending one message on several streams). A stream resumed with
// Last-Event-ID, here or on another replica, replays the log after that id.

// streamBuffer is how many events a stream may lag before the next is left
// to replay (it stays in the log).
const streamBuffer = 32

// sessionTapKey is the sseClients entry the session tap holds. It can never
// be a session id (sealed ids are base64url).
const sessionTapKey = "\x00mcp-session-tap"

// sessionEventTimeout bounds one event-log write or read.
const sessionEventTimeout = 2 * time.Second

// streamEvent is one message on a session's GET stream.
type streamEvent struct {
	id   string // "" when the event log could not record it
	data []byte
}

// sessionStream is one open GET stream: its own registration, so a second
// stream on the session never replaces or removes the first's (bug 21).
type sessionStream struct {
	ch   chan streamEvent
	done chan struct{} // closed when the session ends or the server closes
	once sync.Once
}

func (st *sessionStream) end() { st.once.Do(func() { close(st.done) }) }

// streamHub is this process's registry of open GET streams, by session hash,
// oldest first.
type waiterKey struct {
	sessionHash string
	reqID       string
}

type streamHub struct {
	mu      sync.Mutex
	streams map[string][]*sessionStream
	waiters map[waiterKey]chan *Message
	closed  bool

	tapOnce sync.Once
	tapStop chan struct{}
}

func newStreamHub() *streamHub {
	return &streamHub{
		streams: map[string][]*sessionStream{},
		waiters: map[waiterKey]chan *Message{},
		tapStop: make(chan struct{}),
	}
}

// register adds a stream for the session; false once the hub is closed.
func (h *streamHub) register(hash string) (*sessionStream, bool) {
	return h.registerLimited(hash, 0)
}

// registerLimited is a local buffer bound, not the shared lease quota.
func (h *streamHub) registerLimited(hash string, limit int) (*sessionStream, bool) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.closed || (limit > 0 && len(h.streams[hash]) >= limit) {
		return nil, false
	}
	st := &sessionStream{ch: make(chan streamEvent, streamBuffer), done: make(chan struct{})}
	h.streams[hash] = append(h.streams[hash], st)
	return st, true
}

// unregister removes exactly st, leaving the session's other streams.
func (h *streamHub) unregister(hash string, st *sessionStream) {
	h.mu.Lock()
	defer h.mu.Unlock()
	list := h.streams[hash]
	for i, other := range list {
		if other == st {
			list = append(list[:i:i], list[i+1:]...)
			break
		}
	}
	if len(list) == 0 {
		delete(h.streams, hash)
	} else {
		h.streams[hash] = list
	}
}

// deliver hands ev to one open stream of the session, newest first (an
// older one may be a connection the client has given up on). It reports
// false when no stream took it; the event log still has it.
func (h *streamHub) deliver(hash string, ev streamEvent) bool {
	h.mu.Lock()
	defer h.mu.Unlock()
	list := h.streams[hash]
	for i := len(list) - 1; i >= 0; i-- {
		select {
		case list[i].ch <- ev:
			return true
		default:
		}
	}
	return false
}

func (h *streamHub) hasStreams(hash string) bool {
	h.mu.Lock()
	defer h.mu.Unlock()
	return len(h.streams[hash]) > 0
}

func (h *streamHub) streamCount(hash string) int {
	h.mu.Lock()
	defer h.mu.Unlock()
	return len(h.streams[hash])
}

// endSession ends the session's streams here (DELETE, or found gone).
func (h *streamHub) endSession(hash string) {
	h.mu.Lock()
	list := h.streams[hash]
	delete(h.streams, hash)
	var stale []chan *Message
	for k, ch := range h.waiters {
		if k.sessionHash == hash {
			stale = append(stale, ch)
			delete(h.waiters, k)
		}
	}
	h.mu.Unlock()
	for _, st := range list {
		st.end()
	}
	for _, ch := range stale {
		close(ch)
	}
}

// close ends every stream and stops the tap; nothing registers after it.
func (h *streamHub) close() {
	h.mu.Lock()
	h.closed = true
	all := h.streams
	h.streams = map[string][]*sessionStream{}
	allWaiters := h.waiters
	h.waiters = map[waiterKey]chan *Message{}
	h.mu.Unlock()
	close(h.tapStop)
	for _, list := range all {
		for _, st := range list {
			st.end()
		}
	}
	for _, ch := range allWaiters {
		close(ch)
	}
}

// ensureSessionTap registers, once, the channel notifyToolsChanged
// broadcasts to (sseClients), and starts the goroutine that publishes each
// broadcast to every live session this process holds, open stream or not, so
// a client that reconnects with Last-Event-ID gets what it missed. Close
// (server.go) closes the channel after it ends the sessions.
func (s *Server) ensureSessionTap() {
	hub := s.sessions.hub
	hub.tapOnce.Do(func() {
		ch := make(chan []byte, streamBuffer)
		hub.mu.Lock()
		closed := hub.closed
		hub.mu.Unlock()
		if closed {
			return
		}
		s.sseMu.Lock()
		s.sseClients[sessionTapKey] = ch
		s.sseMu.Unlock()
		go s.runSessionTap(ch, hub.tapStop)
	})
}

func (s *Server) runSessionTap(ch <-chan []byte, stop <-chan struct{}) {
	for {
		select {
		case <-stop:
			return
		case data, ok := <-ch:
			if !ok {
				return
			}
			for _, msg := range coalesce(data, ch) {
				s.sessions.sessions.Range(func(_, v interface{}) bool {
					if sess := v.(*Session); sess.IdleSince() <= s.sessions.ttl {
						s.publishSessionEvent(sess, msg)
					}
					return true
				})
			}
		}
	}
}

// coalesce returns first and the broadcasts already queued behind it, each
// distinct message once: a burst of identical tools/list_changed costs one
// pass over the sessions, not one per broadcast.
func coalesce(first []byte, ch <-chan []byte) [][]byte {
	msgs := [][]byte{first}
	for {
		select {
		case data, ok := <-ch:
			if !ok {
				return msgs
			}
			if !slices.ContainsFunc(msgs, func(m []byte) bool { return bytes.Equal(m, data) }) {
				msgs = append(msgs, data)
			}
		default:
			return msgs
		}
	}
}

// publishSessionEvent logs data in the session's event log and hands it to
// one of its open streams here. A session the store no longer holds is
// forgotten instead.
func (s *Server) publishSessionEvent(sess *Session, data []byte) {
	ctx, cancel := context.WithTimeout(context.Background(), sessionEventTimeout)
	defer cancel()
	var id string
	if log, ok := s.sessionStore().(SessionEventLog); ok {
		eventID, alive, err := log.AppendSessionEvent(ctx, sess.key(), sess.eventsKey(), data, sessionEventLogMax, s.sessions.ttl)
		switch {
		case err != nil:
			// Delivered live without an id: it cannot be replayed.
			slog.Warn("mcp session event not logged", "session_hash", sess.Hash(), "error", err)
		case !alive:
			s.sessions.forget(sess.ID)
			return
		default:
			id = eventID
		}
	} else {
		id = s.sessions.events.append(sess.eventsKey(), data)
	}
	s.sessions.hub.deliver(sess.Hash(), streamEvent{id: id, data: data})
}

// sessionEventsAfter calls each for the session's logged events after
// afterID, oldest first.
func (s *Server) sessionEventsAfter(ctx context.Context, sess *Session, afterID string, each func(id string, data []byte)) error {
	if log, ok := s.sessionStore().(SessionEventLog); ok {
		ctx, cancel := context.WithTimeout(ctx, sessionEventTimeout)
		defer cancel()
		return log.SessionEventsAfter(ctx, sess.eventsKey(), afterID, sessionEventLogMax, each)
	}
	s.sessions.events.after(sess.eventsKey(), afterID, sessionEventLogMax, each)
	return nil
}

// errNoSessionStream is returned when a session has no active GET SSE stream
// to deliver a server-initiated JSON-RPC request.
var errNoSessionStream = errors.New("mcp: session has no open server-to-client stream")

func canonicalRPCID(raw json.RawMessage) string {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 {
		return ""
	}
	var s string
	if json.Unmarshal(trimmed, &s) == nil {
		return "s:" + s
	}
	var n json.Number
	dec := json.NewDecoder(bytes.NewReader(trimmed))
	dec.UseNumber()
	if dec.Decode(&n) == nil {
		return "n:" + n.String()
	}
	return "r:" + string(trimmed)
}

func (h *streamHub) registerWaiter(hash string, rawID json.RawMessage) (chan *Message, func(), bool) {
	key := waiterKey{sessionHash: hash, reqID: canonicalRPCID(rawID)}
	if key.sessionHash == "" || key.reqID == "" {
		return nil, func() {}, false
	}
	h.mu.Lock()
	defer h.mu.Unlock()
	if h.closed || len(h.streams[hash]) == 0 {
		return nil, func() {}, false
	}
	if _, dup := h.waiters[key]; dup {
		return nil, func() {}, false
	}
	ch := make(chan *Message, 1)
	h.waiters[key] = ch
	cleanup := func() {
		h.mu.Lock()
		if cur, ok := h.waiters[key]; ok && cur == ch {
			delete(h.waiters, key)
		}
		h.mu.Unlock()
	}
	return ch, cleanup, true
}

func (h *streamHub) deliverResponse(hash string, msg *Message) bool {
	if msg == nil {
		return false
	}
	key := waiterKey{sessionHash: hash, reqID: canonicalRPCID(msg.ID)}
	if key.sessionHash == "" || key.reqID == "" {
		return false
	}
	h.mu.Lock()
	ch, ok := h.waiters[key]
	if ok {
		delete(h.waiters, key)
	}
	h.mu.Unlock()
	if !ok {
		return false
	}
	copied := *msg
	select {
	case ch <- &copied:
		return true
	default:
		return false
	}
}

// HasOpenSessionStream reports whether sess currently has an open SSE GET
// stream on this gateway process able to receive server-initiated requests.
func (s *Server) HasOpenSessionStream(sess *Session) bool {
	if s == nil || s.sessions == nil || s.sessions.hub == nil || sess == nil {
		return false
	}
	return s.sessions.hub.hasStreams(sess.Hash())
}

// SendSessionRequest publishes a server-initiated JSON-RPC request over sess's
// active SSE stream and blocks until the client POSTs the matching JSON-RPC
// response, the session closes, or ctx expires.
func (s *Server) SendSessionRequest(ctx context.Context, sess *Session, reqID json.RawMessage, payload []byte) (*Message, error) {
	if s == nil || s.sessions == nil || s.sessions.hub == nil || sess == nil {
		return nil, errNoSessionStream
	}
	ch, cleanup, ok := s.sessions.hub.registerWaiter(sess.Hash(), reqID)
	if !ok {
		return nil, errNoSessionStream
	}
	defer cleanup()
	s.publishSessionEvent(sess, payload)
	select {
	case resp, open := <-ch:
		if !open || resp == nil {
			return nil, errors.New("mcp: session closed before client responded")
		}
		return resp, nil
	case <-ctx.Done():
		return nil, ctx.Err()
	}
}

// deliverClientResponse routes a client's JSON-RPC response on POST /mcp to a
// pending server-initiated request waiter after verifying session binding.
func (s *Server) deliverClientResponse(r *http.Request, msg *Message) {
	if s == nil || s.sessions == nil || s.sessions.hub == nil || r == nil || msg == nil {
		return
	}
	sid := r.Header.Get("MCP-Session-Id")
	if sid == "" {
		return
	}
	sess, err := s.resumeSession(r.Context(), sid, r)
	if err != nil || sess == nil {
		return
	}
	s.sessions.hub.deliverResponse(sess.Hash(), msg)
}
