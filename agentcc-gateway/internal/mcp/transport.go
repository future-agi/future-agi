package mcp

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/mcp/contentbounds"
	"github.com/futureagi/agentcc-gateway/internal/mcp/contentpolicy"
	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
	"github.com/futureagi/agentcc-gateway/internal/mcp/egress"
	"github.com/futureagi/agentcc-gateway/internal/mcp/upstream/ratelimit"
	"github.com/futureagi/agentcc-gateway/internal/mcp/upstream/wire"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Transport abstracts communication with an MCP server.
type Transport interface {
	// Send sends a JSON-RPC message and returns the response.
	// For notifications (no ID), the response may be nil.
	Send(ctx context.Context, msg *Message) (*Message, error)
	// Close shuts down the transport.
	Close() error
	// Healthy returns whether the transport is operational.
	Healthy() bool
}

// sendOptions are one request's additions on an HTTP transport.
type sendOptions struct {
	// auth replaces the server's configured credential for this request.
	auth *AuthOverride
	// header holds the forwarded and mirrored headers; the transport's own
	// (credential, session, protocol version) are set after it and win.
	header http.Header
	// maxBytes bounds the answer; 0 keeps the transport's bound.
	maxBytes int64
}

// optionSender is a transport that sends one request with sendOptions: the
// HTTP ones. stdio has no headers to carry them.
type optionSender interface {
	sendWith(ctx context.Context, msg *Message, opts sendOptions) (*Message, error)
}

var (
	// errSessionNotFound is HTTP 404 on a request that carried a legacy
	// session id: the upstream ended the session (it is checked before the
	// request is served).
	errSessionNotFound = errors.New("mcp upstream: session not found (HTTP 404)")
	// errStreamUnsupported is an upstream with no stream of that kind.
	errStreamUnsupported = errors.New("mcp upstream: no notification stream")
	errTooManyRedirects  = errors.New("mcp upstream: stopped after 5 redirects")
	// errUndecodable is an upstream answer that is not the JSON-RPC message
	// it should be (attributed to the upstream).
	errUndecodable = errors.New("mcp upstream: an answer that does not decode")
)

// HTTPStatusError is an upstream's non-2xx answer, with its JSON-RPC error
// when the body was one.
type HTTPStatusError struct {
	Status int
	RPC    *RPCError
	Body   string
}

func (e *HTTPStatusError) Error() string {
	if e.RPC != nil {
		return fmt.Sprintf("http %d: JSON-RPC error %d: %s", e.Status, e.RPC.Code, e.RPC.Message)
	}
	if e.Body != "" {
		return fmt.Sprintf("http %d: %s", e.Status, e.Body)
	}
	return fmt.Sprintf("http %d", e.Status)
}

type responseScrubberKey struct{}

// responseScrubber collects per-request credtemplate.Template scrubbers while
// an upstream HTTP round-trip runs so echoed non-Bearer secrets (custom
// headers, query params, Basic credentials) are scrubbed before reaching
// callers, without retaining keys past the request or breaking sealed custody.
type responseScrubber struct {
	mu    sync.Mutex
	funcs []func(string) string
}

func newResponseScrubber(ctx context.Context, tpl *credtemplate.Template) (context.Context, *responseScrubber) {
	s := &responseScrubber{}
	if tpl != nil {
		s.add(tpl.Scrub)
	}
	return context.WithValue(ctx, responseScrubberKey{}, s), s
}

func (s *responseScrubber) add(fn func(string) string) {
	if s == nil || fn == nil {
		return
	}
	s.mu.Lock()
	s.funcs = append(s.funcs, fn)
	s.mu.Unlock()
}

func (s *responseScrubber) fn() func(string) string {
	if s == nil {
		return nil
	}
	s.mu.Lock()
	fns := slices.Clone(s.funcs)
	s.mu.Unlock()
	if len(fns) == 0 {
		return nil
	}
	return func(text string) string {
		for _, fn := range fns {
			text = fn(text)
		}
		return text
	}
}

func recordTemplateScrubber(ctx context.Context, tpl *credtemplate.Template) {
	if tpl == nil || ctx == nil {
		return
	}
	if s, ok := ctx.Value(responseScrubberKey{}).(*responseScrubber); ok && s != nil {
		s.add(tpl.Scrub)
	}
}

func scrubRPCError(rpcErr *RPCError, scrub func(string) string) {
	if rpcErr == nil {
		return
	}
	msg := rpcErr.Message
	if scrub != nil {
		msg = scrub(msg)
	}
	rpcErr.Message = models.RedactForCaller(msg)
	if scrub != nil && len(rpcErr.Data) > 0 {
		rpcErr.Data = scrubJSONStrings(rpcErr.Data, scrub)
	}
}

func scrubJSONStrings(raw json.RawMessage, scrub func(string) string) json.RawMessage {
	if scrub == nil || len(raw) == 0 {
		return raw
	}
	var v any
	if err := json.Unmarshal(raw, &v); err != nil {
		return raw
	}
	scrubbed, changed := scrubJSONValue(v, scrub)
	if !changed {
		return raw
	}
	out, err := json.Marshal(scrubbed)
	if err != nil {
		return raw
	}
	return out
}

func scrubJSONValue(v any, scrub func(string) string) (any, bool) {
	switch x := v.(type) {
	case string:
		s := scrub(x)
		return s, s != x
	case []any:
		changed := false
		for i := range x {
			if nv, c := scrubJSONValue(x[i], scrub); c {
				x[i] = nv
				changed = true
			}
		}
		return x, changed
	case map[string]any:
		changed := false
		for k, mv := range x {
			if nv, c := scrubJSONValue(mv, scrub); c {
				x[k] = nv
				changed = true
			}
		}
		return x, changed
	default:
		return v, false
	}
}

// statusError builds the error of a non-2xx reply.
func statusError(rep wire.Reply, scrub func(string) string) error {
	e := &HTTPStatusError{Status: rep.Status}
	var m Message
	if json.Unmarshal(rep.Message, &m) == nil && m.Error != nil {
		scrubRPCError(m.Error, scrub)
		e.RPC = m.Error
	} else if len(rep.Message) > 0 {
		body := rep.Message
		if scrub != nil {
			body = []byte(scrub(string(body)))
		}
		e.Body = models.ReadForCaller(bytes.NewReader(body), 4096)
	}
	return e
}

// --- HTTP Transport ---

// HTTPTransport communicates with an MCP server over Streamable HTTP, at the
// configured URL exactly. It accepts JSON and SSE answers, sends
// MCP-Protocol-Version once a version is negotiated, and bounds every answer.
type HTTPTransport struct {
	client    *http.Client
	url       string
	sessionID atomic.Pointer[string]
	version   atomic.Pointer[string] // sent as MCP-Protocol-Version, except on initialize
	auth      AuthConfig
	maxBytes  int64 // the largest answer; <= 0 = no bound
	healthy   atomic.Bool
	onMessage func(*Message) // the upstream's messages that answer no request
}

// AuthConfig holds authentication settings for an upstream MCP server.
type AuthConfig struct {
	// Governed clients carry only this opaque transport capability. Its payload
	// is private to request_credential.go; no header getter is exposed.
	requestCredential *requestCredential
	Type              string // "bearer", "api_key", "none"
	Token             string // for bearer auth
	Header            string // header name for api_key auth
	Key               string // header value for api_key auth
	// Template places a pushed credential (a header, a query parameter
	// or a secret URL variable, in one part or several) on every request
	// to the server's origin; Type is then empty, and the template wraps the
	// upstream HTTP client's transport. It prints without its values.
	Template *credtemplate.Template
	// Source gives the headers of every request to the server when it is
	// sent (the organization's signed-in account's token, fetched just
	// in time); Type is then empty. A request it cannot give headers for is
	// not sent.
	Source HeaderSource
}

// Secrets returns the non-empty credential values configured for upstream MCP
// authentication so error logs can redact them even without a recognised key shape.
func (a AuthConfig) Secrets() []string {
	var out []string
	if a.Token != "" {
		out = append(out, a.Token)
	}
	if a.Key != "" {
		out = append(out, a.Key)
	}
	return out
}

// HeaderSource gives the credential headers of one upstream request. Its
// errors never carry a credential.
type HeaderSource interface {
	Header(ctx context.Context) (http.Header, error)
}

// RequestTemplateSource is an optional extension of HeaderSource for dynamic
// credentials (such as platform-managed vendor MCP keys) that may place a
// secret in a custom header or query parameter and require per-request
// credtemplate origin-pinning and secret scrubbing.
type RequestTemplateSource interface {
	HeaderSource
	Template(ctx context.Context, rawURL string) (*credtemplate.Template, error)
}

// SensitiveHeaderSource is an optional extension of HeaderSource reporting
// non-Authorization header names its requests may attach so the egress guard
// strips them on redirects and redacts them in logs.
type SensitiveHeaderSource interface {
	SensitiveHeaders() []string
}

// sourceTransport sets each request's credential headers (or per-request
// credtemplate placement) from a HeaderSource as it is sent, over next.
type sourceTransport struct {
	next http.RoundTripper
	src  HeaderSource
}

func (t sourceTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	next := t.next
	if ts, ok := t.src.(RequestTemplateSource); ok {
		tpl, err := ts.Template(req.Context(), req.URL.String())
		if err != nil {
			if req.Body != nil {
				_ = req.Body.Close()
			}
			return nil, err
		}
		recordTemplateScrubber(req.Context(), tpl)
		next = tpl.RoundTripper(next)
	} else {
		h, err := t.src.Header(req.Context())
		if err != nil {
			if req.Body != nil {
				_ = req.Body.Close()
			}
			return nil, err
		}
		req = req.Clone(req.Context())
		for name, values := range h {
			req.Header[http.CanonicalHeaderKey(name)] = slices.Clone(values)
		}
	}
	return next.RoundTrip(req)
}

// NewHTTPTransport creates a transport for an HTTP-based MCP server at url,
// dialling with a plain net.Dialer and no answer bound.
func NewHTTPTransport(url string, auth AuthConfig) *HTTPTransport {
	return newHTTPTransport(url, auth, nil, 0)
}

func newHTTPTransport(url string, auth AuthConfig, dialer Dialer, maxBytes int64) *HTTPTransport {
	t := &HTTPTransport{
		client:   upstreamHTTPClient(dialer, auth),
		url:      url,
		auth:     auth,
		maxBytes: maxBytes,
	}
	t.healthy.Store(true)
	return t
}

// guardedClients are dialers with an HTTP client of their own: the probe step's
// egress.Dialer, whose client adds the HTTPS rule and checks redirects.
type guardedClients interface {
	HTTPClient(timeout time.Duration, sensitive ...string) *http.Client
}

// upstreamHTTPClient is the client every upstream request goes through,
// dialling with dialer (nil: net.Dialer). It has no overall timeout and no
// response-header timeout: each call is bounded by its context (the server's
// timeout_ms or tool_call_timeout), and a tool may take minutes before its
// headers come. It follows a redirect only within the URL's origin, so no
// per-call credential leaves it.
func upstreamHTTPClient(dialer Dialer, auth AuthConfig) *http.Client {
	var c *http.Client
	if g, ok := dialer.(guardedClients); ok {
		c = g.HTTPClient(0, auth.sensitiveHeaders()...)
		if tr, ok := c.Transport.(*http.Transport); ok {
			tr.ResponseHeaderTimeout = 0
		}
	} else {
		if dialer == nil {
			dialer = &net.Dialer{Timeout: 30 * time.Second}
		}
		c = &http.Client{Transport: &http.Transport{
			Proxy:               nil,
			DialContext:         dialer.DialContext,
			MaxIdleConns:        10,
			MaxIdleConnsPerHost: 10,
			IdleConnTimeout:     90 * time.Second,
		}}
	}
	inner := c.CheckRedirect
	c.CheckRedirect = func(req *http.Request, via []*http.Request) error {
		if inner != nil {
			if err := inner(req, via); err != nil {
				return err
			}
		} else if len(via) >= 5 {
			return errTooManyRedirects
		}
		if req.URL.Scheme != via[0].URL.Scheme || !strings.EqualFold(req.URL.Host, via[0].URL.Host) {
			return http.ErrUseLastResponse
		}
		return nil
	}
	if auth.Template != nil {
		// Outermost, over the guard's transport (whose response-header
		// timeout is already cleared): the guard still checks every dial.
		c.Transport = auth.Template.RoundTripper(c.Transport)
	}
	if auth.Source != nil {
		// The same: the redirect rule above keeps the headers on the origin.
		c.Transport = sourceTransport{next: c.Transport, src: auth.Source}
	}
	installRequestCredential(c, auth)
	// Last, since the steps before look for an *http.Transport.
	c.Transport = answer.Near(c.Transport)
	return c
}

func (t *HTTPTransport) Send(ctx context.Context, msg *Message) (*Message, error) {
	return t.sendWith(ctx, msg, sendOptions{})
}

func (t *HTTPTransport) sendWith(ctx context.Context, msg *Message, opts sendOptions) (*Message, error) {
	body, err := json.Marshal(msg)
	if err != nil {
		return nil, fmt.Errorf("marshal request: %w", err)
	}
	maxBytes := contentpolicy.ByteLimit(t.maxBytes, opts.maxBytes)
	sid := t.session()
	postCtx, scrubber := newResponseScrubber(ctx, t.auth.Template)
	rep, err := wire.Post(postCtx, wire.Exchange{
		Client:    t.client,
		URL:       t.url,
		Header:    t.headers(http.MethodPost, msg.Method, opts),
		Body:      body,
		ID:        msg.ID,
		MaxBytes:  maxBytes,
		OnMessage: func(raw []byte) { deliverRaw(raw, t.onMessage) },
	})
	if err != nil {
		var limited *ratelimit.Error
		if !errors.As(err, &limited) && !errors.Is(err, wire.ErrTooLarge) && ctx.Err() == nil {
			t.healthy.Store(false)
		}
		if strings.HasPrefix(err.Error(), "create request:") {
			return nil, err
		}
		var ue *url.Error
		if errors.As(err, &ue) {
			redacted := models.RedactURLError(err)
			var refused *egress.RefusedError
			if errors.As(err, &refused) {
				return nil, &refusedURLError{
					text:     "http request: " + redacted.Error(),
					redacted: redacted,
					refused:  refused,
				}
			}
			return nil, withFault(err, fmt.Errorf("http request: %w", redacted))
		}
		return nil, fmt.Errorf("http request: %w", err)
	}

	// Store session ID from response.
	if s := rep.Header.Get("Mcp-Session-Id"); s != "" {
		t.sessionID.Store(&s)
	}
	switch {
	case rep.Status == http.StatusAccepted || rep.Status == http.StatusNoContent:
		if msg.IsNotification() || msg.IsResponse() {
			return nil, nil
		}
		return nil, &wire.StatusError{Status: rep.Status, Text: fmt.Sprintf("http %d: no answer to %s", rep.Status, msg.Method)}
	case rep.Status == http.StatusNotFound && sid != "":
		return nil, errSessionNotFound
	case rep.Status/100 != 2:
		return nil, statusError(rep, scrubber.fn())
	}
	t.healthy.Store(true)
	if msg.IsNotification() || msg.IsResponse() {
		return nil, nil
	}
	var result Message
	if err := answer.Unmarshal(ctx, rep.Message, &result); err != nil {
		return nil, fmt.Errorf("%w: %w", errUndecodable, err)
	}
	if result.Error != nil {
		scrubRPCError(result.Error, scrubber.fn())
	}
	return &result, nil
}

// headers are one request's headers: the method's, then opts.header (the
// forwarded and mirrored ones), then the transport's own, which win.
func (t *HTTPTransport) headers(httpMethod, method string, opts sendOptions) http.Header {
	opts = credentialSendOptions(t.auth, opts)
	h := http.Header{}
	for k, vs := range opts.header {
		h[http.CanonicalHeaderKey(k)] = append([]string(nil), vs...)
	}
	if httpMethod == http.MethodPost {
		h.Set("Content-Type", "application/json")
		h.Set("Accept", "application/json, text/event-stream")
	} else {
		h.Set("Accept", "text/event-stream")
	}
	if opts.auth != nil {
		for k, vs := range opts.auth.Header {
			h[http.CanonicalHeaderKey(k)] = append([]string(nil), vs...)
		}
	} else {
		t.applyAuth(h)
	}
	if v := t.version.Load(); v != nil && method != MethodInitialize {
		h.Set("MCP-Protocol-Version", *v)
	}
	if sid := t.session(); sid != "" && method != MethodInitialize {
		h.Set("Mcp-Session-Id", sid) // an initialize starts a new session
	}
	return h
}

// session is the legacy session id, or "".
func (t *HTTPTransport) session() string {
	if sid := t.sessionID.Load(); sid != nil {
		return *sid
	}
	return ""
}

// setVersion makes v the MCP-Protocol-Version of every later request.
func (t *HTTPTransport) setVersion(v string) { t.version.Store(&v) }

// stream opens a long-lived notification stream (a legacy session's GET
// stream, or a 2026-07-28 subscriptions/listen POST when listen is set) and
// hands each message to onMessage until ctx ends or the stream does.
func (t *HTTPTransport) stream(ctx context.Context, listen *Message, header http.Header, onMessage func(*Message)) error {
	httpMethod, method := http.MethodGet, ""
	var body io.Reader
	if listen != nil {
		raw, err := json.Marshal(listen)
		if err != nil {
			return err
		}
		httpMethod, method, body = http.MethodPost, listen.Method, bytes.NewReader(raw)
	}
	req, err := http.NewRequestWithContext(ctx, httpMethod, t.url, body)
	if err != nil {
		return err
	}
	req.Header = t.headers(httpMethod, method, sendOptions{header: header})
	sid := t.session()
	resp, err := t.client.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if limited := ratelimit.FromResponse(resp.StatusCode, resp.Header); limited != nil {
		return limited
	}
	switch {
	case resp.StatusCode == http.StatusNotFound && sid != "" && listen == nil:
		return errSessionNotFound
	case resp.StatusCode/100 != 2 || !wire.IsEventStream(resp.Header):
		return fmt.Errorf("%w: http %d", errStreamUnsupported, resp.StatusCode)
	}
	events := wire.NewReader(resp.Body, contentpolicy.ByteLimit(t.maxBytes))
	for {
		ev, err := events.Next()
		if err != nil {
			if errors.Is(err, io.EOF) || ctx.Err() != nil {
				return nil
			}
			return err
		}
		if ev.Name == "" || ev.Name == "message" {
			if err := contentpolicy.Envelope(ev.Data, t.maxBytes); err != nil {
				return err
			}
			deliverRaw(ev.Data, onMessage)
		}
	}
}

func (t *HTTPTransport) Close() error {
	t.client.CloseIdleConnections()
	return nil
}

func (t *HTTPTransport) Healthy() bool {
	return t.healthy.Load()
}

// applyAuth sets the server's configured credential.
func (t *HTTPTransport) applyAuth(h http.Header) {
	switch t.auth.Type {
	case "bearer":
		h.Set("Authorization", "Bearer "+t.auth.Token)
	case "api_key":
		if t.auth.Header != "" {
			h.Set(t.auth.Header, t.auth.Key)
		}
	}
}

// deliverRaw decodes one upstream message and hands it to sink; a message
// that does not decode is dropped.
func deliverRaw(raw []byte, sink func(*Message)) {
	if sink == nil {
		return
	}
	if contentpolicy.Envelope(raw, 0) != nil {
		return
	}
	var m Message
	if json.Unmarshal(raw, &m) == nil && m.JSONRPC == "2.0" {
		sink(&m)
	}
}

// --- HTTP+SSE Transport (2024-11-05) ---

// SSETransport speaks the 2024-11-05 HTTP+SSE transport (a server whose
// transport is "sse"): one GET stream per connection, requests POSTed to the
// endpoint it names, answers read from the stream.
type SSETransport struct {
	client    *http.Client
	url       string
	auth      AuthConfig
	maxBytes  int64
	onMessage func(*Message)
	onDead    func(error)
	session   atomic.Pointer[wire.Session]
}

func newSSETransport(url string, auth AuthConfig, dialer Dialer, maxBytes int64) *SSETransport {
	return &SSETransport{client: upstreamHTTPClient(dialer, auth), url: url, auth: auth, maxBytes: maxBytes}
}

// Start opens the stream; ctx bounds the wait for its endpoint event only.
func (t *SSETransport) Start(ctx context.Context) error {
	h := http.Header{}
	(&HTTPTransport{auth: t.auth}).applyAuth(h)
	s, err := wire.OpenSession(ctx, wire.SessionOptions{
		Client:    t.client,
		URL:       t.url,
		Header:    h,
		MaxBytes:  t.maxBytes,
		OnMessage: func(raw []byte) { deliverRaw(raw, t.onMessage) },
		OnDead:    t.onDead,
	})
	if err != nil {
		return err
	}
	t.session.Store(s)
	return nil
}

func (t *SSETransport) Send(ctx context.Context, msg *Message) (*Message, error) {
	return t.sendWith(ctx, msg, sendOptions{})
}

func (t *SSETransport) sendWith(ctx context.Context, msg *Message, opts sendOptions) (*Message, error) {
	opts = credentialSendOptions(t.auth, opts)
	s := t.session.Load()
	if s == nil {
		return nil, errors.New("mcp upstream: HTTP+SSE stream not open")
	}
	body, err := json.Marshal(msg)
	if err != nil {
		return nil, fmt.Errorf("marshal request: %w", err)
	}
	header := opts.header.Clone()
	if header == nil {
		header = http.Header{}
	}
	if opts.auth != nil {
		for k, vs := range opts.auth.Header {
			header[http.CanonicalHeaderKey(k)] = append([]string(nil), vs...)
		}
	}
	id := msg.ID
	if msg.IsResponse() {
		id = nil // an answer to the server's own request waits for nothing
	}
	postCtx, scrubber := newResponseScrubber(ctx, t.auth.Template)
	raw, err := s.Send(postCtx, id, body, header, opts.auth == nil)
	if err != nil || id == nil {
		return nil, err
	}
	var result Message
	answer.InTurn(ctx, len(raw), func() {
		if err = contentpolicy.Envelope(raw, contentpolicy.ByteLimit(t.maxBytes, opts.maxBytes)); err != nil {
			err = contentTransportError(err)
		} else if err = json.Unmarshal(raw, &result); err != nil {
			err = fmt.Errorf("%w: %w", errUndecodable, err)
		}
	})
	if err != nil {
		return nil, err
	}
	if result.Error != nil {
		scrubRPCError(result.Error, scrubber.fn())
	}
	return &result, nil
}

// Err is why the stream ended, or nil while it runs.
func (t *SSETransport) Err() error {
	if s := t.session.Load(); s != nil {
		return s.Err()
	}
	return nil
}

func (t *SSETransport) Close() error {
	if s := t.session.Load(); s != nil {
		s.Close()
	}
	t.client.CloseIdleConnections()
	return nil
}

func (t *SSETransport) Healthy() bool {
	s := t.session.Load()
	return s != nil && s.Err() == nil
}

// contentTransportError preserves the public byte-limit sentinel for transports
// that already supplied a decoded message; structural failures stay value-free.
func contentTransportError(err error) error {
	var refusal *contentbounds.Error
	if errors.As(err, &refusal) && refusal.Code() == contentbounds.CodeReadBytes {
		return ErrResultTooLarge
	}
	return err
}

// refusedURLError keeps URL credentials redacted while preserving *egress.RefusedError
// (which carries no URL, host, or IP) for callers inspecting egress refusals via errors.As.
type refusedURLError struct {
	text     string
	redacted error
	refused  *egress.RefusedError
}

func (e *refusedURLError) Error() string   { return e.text }
func (e *refusedURLError) Unwrap() []error { return []error{e.redacted, e.refused} }
