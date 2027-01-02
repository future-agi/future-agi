package mcp

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp/meter"
	"github.com/futureagi/agentcc-gateway/internal/mcp/upstream/ratelimit"
	"github.com/futureagi/agentcc-gateway/internal/mcp/upstream/wire"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

// Step 17 of the tools/call chain, and the upstream reads of resources/read
// and prompts/get (chain.go).
const (
	hookCallUpstream = "callUpstream"
	hookReadResource = "readResource"
	hookGetPrompt    = "getPrompt"
)

// MetaKeyUpstreamError carries an upstream's own JSON-RPC error, {code,
// message}, on an upstream_error result.
const MetaKeyUpstreamError = "io.futureagi/upstream_error"

// callUpstream sends the call to the upstream server and keeps the result,
// raw, in cc.Result. The call is bounded by the server's timeout_ms, else
// tool_call_timeout, else longCalls, and by the caller's deadline; an upstream's JSON-RPC
// error keeps its code (in-band upstream_error, attribution upstream), a
// failure is attributed to the network or a timeout.
//
// Refusal: upstream_error.
// Keep observeHook as its first statement.
func callUpstream(s *Server, cc *CallContext) *Denial {
	observeHook(cc, hookCallUpstream)
	regTool := cc.legacy.tool
	if regTool == nil {
		return upstreamUnavailable(cc.Upstream.ServerID)
	}
	client, d := s.callClient(cc, regTool.Server)
	if d != nil {
		return d
	}
	args := cc.Args
	if len(args) == 0 && cc.legacy.arguments != nil {
		args, _ = json.Marshal(cc.legacy.arguments)
	}
	opts := s.upstreamCallOptions(cc, client, MethodToolsCall)

	// Dispatched once the request's bytes were written to the upstream (the
	// client's WithDispatchNotice), so a call that never left the gateway (a
	// failed dial, a refused connection) is neither reported nor metered as
	// executed. The notice may come from the transport's
	// goroutine: it lands in an atomic read once the call returns.
	var dispatched atomic.Bool
	ctx := WithDispatchNotice(cc.Context(), func() { dispatched.Store(true) })
	ctx, stopRelay := prepareUpstreamCallContext(ctx, cc, client, opts)
	defer stopRelay(true)
	start := time.Now()
	cc.Timings.UpstreamStarted = start
	raw, err := client.CallToolRaw(ctx, regTool.OrigName, args, opts)
	stopRelay(err != nil)
	duration := time.Since(start) - answer.Waited(ctx, start)
	cc.Timings.UpstreamEnded = start.Add(duration)
	cc.Dispatched = dispatched.Load()

	var result ToolCallResult
	var limited *Denial
	if err == nil {
		answer.InTurn(ctx, len(raw), func() {
			if err = decodeResult(raw, &result); err == nil {
				limited = upstreamRateLimitResult(&result)
			}
		})
	}
	if !answer.HasWaited(err) { // that says nothing about the tool
		regTool.Stats.RecordCall(duration, err != nil || result.IsError)
	}
	if err != nil {
		slog.Error("mcp tool call failed",
			"tool", cc.Tool.ExposedName,
			"server", regTool.Server,
			"duration", duration,
			// Raw upstream error text can contain PII even after credential scrubbing.
			"error_origin", upstreamAttribution(err),
		)
		return upstreamFailure(cc, "tool call failed", err)
	}
	if limited != nil {
		return limited
	}
	cc.Executed = true
	cc.legacy.toolResult = &result
	cc.Result = raw
	cc.IsError = result.IsError
	return nil
}

// readResource reads a resource from its upstream server, raw.
//
// Refusal: the upstream's own JSON-RPC error, else
// upstream_error. Keep observeHook as its first statement.
func readResource(s *Server, cc *CallContext) *Denial {
	observeHook(cc, hookReadResource)
	regRes := cc.legacy.resource
	if regRes == nil {
		return upstreamUnavailable("")
	}
	client, d := s.callClient(cc, regRes.Server)
	if d != nil {
		return d
	}
	opts := s.upstreamCallOptions(cc, client, MethodResourcesRead)
	ctx, stopRelay := prepareUpstreamCallContext(cc.Context(), cc, client, opts)
	defer stopRelay(true)
	raw, err := client.ReadResourceRaw(ctx, cc.legacy.resourceURI, opts)
	stopRelay(err != nil)
	var result ReadResourceResult
	if err == nil {
		answer.InTurn(cc.Context(), len(raw), func() { err = decodeResult(raw, &result) })
	}
	if err != nil {
		return protocolFailure(upstreamFailure(cc, "resources/read failed", err))
	}
	cc.legacy.readResult = &result
	cc.Result = raw
	return nil
}

// getPrompt gets a prompt from its upstream server, under its upstream name.
//
// Refusal: the upstream's own JSON-RPC error, else
// upstream_error. Keep observeHook as its first statement.
func getPrompt(s *Server, cc *CallContext) *Denial {
	observeHook(cc, hookGetPrompt)
	regPrompt := cc.legacy.prompt
	if regPrompt == nil {
		return upstreamUnavailable("")
	}
	client, d := s.callClient(cc, regPrompt.Server)
	if d != nil {
		return d
	}

	// Forward with original (un-namespaced) prompt name.
	origName := regPrompt.Prompt.Name
	// Strip the server prefix to get original name.
	if idx := len(regPrompt.Server) + len(s.registry.Separator()); idx < len(origName) {
		origName = origName[idx:]
	}
	var args json.RawMessage
	if cc.legacy.promptArgs != nil {
		args, _ = json.Marshal(cc.legacy.promptArgs)
	}
	opts := s.upstreamCallOptions(cc, client, MethodPromptsGet)
	ctx, stopRelay := prepareUpstreamCallContext(cc.Context(), cc, client, opts)
	defer stopRelay(true)
	raw, err := client.GetPromptRaw(ctx, origName, args, opts)
	stopRelay(err != nil)
	var result GetPromptResult
	if err == nil {
		answer.InTurn(cc.Context(), len(raw), func() { err = decodeResult(raw, &result) })
	}
	if err != nil {
		return protocolFailure(upstreamFailure(cc, "prompts/get failed", err))
	}
	cc.legacy.promptResult = &result
	cc.Result = raw
	return nil
}

const maxQueuedUpstreamNotifications = 16

// notificationRelay decouples upstream reader goroutines (notably a shared
// StdioTransport.readLoop) from downstream SSE socket writes. A stalled caller
// fills its own bounded latest-wins queue without blocking other callers on the
// same upstream; normal callers flush all queued progress before the final
// response is written, with zero goroutines spawned when no notifications arrive.
type notificationRelay struct {
	ctx      context.Context
	mu       sync.Mutex
	cond     *sync.Cond
	queue    []*Message
	started  bool
	closed   bool
	dropRest bool
	done     chan struct{}
	stopOnce sync.Once
}

func newNotificationRelay(ctx context.Context) *notificationRelay {
	r := &notificationRelay{ctx: ctx}
	r.cond = sync.NewCond(&r.mu)
	return r
}

func (r *notificationRelay) Enqueue(m *Message) {
	if m == nil {
		return
	}
	r.mu.Lock()
	if r.closed {
		r.mu.Unlock()
		return
	}
	if !r.started {
		r.started = true
		r.done = make(chan struct{})
		go r.run()
	}
	if len(r.queue) >= maxQueuedUpstreamNotifications {
		copy(r.queue, r.queue[1:])
		r.queue[len(r.queue)-1] = m
	} else {
		r.queue = append(r.queue, m)
	}
	r.cond.Signal()
	r.mu.Unlock()
}

func (r *notificationRelay) run() {
	defer close(r.done)
	for {
		r.mu.Lock()
		for len(r.queue) == 0 && !r.closed {
			r.cond.Wait()
		}
		if len(r.queue) == 0 || (r.closed && r.dropRest) {
			r.queue = nil
			r.mu.Unlock()
			return
		}
		msg := r.queue[0]
		r.queue[0] = nil
		r.queue = r.queue[1:]
		if len(r.queue) == 0 {
			r.queue = r.queue[:0]
		}
		r.mu.Unlock()

		if r.ctx.Err() != nil {
			r.mu.Lock()
			r.closed = true
			r.dropRest = true
			r.queue = nil
			r.mu.Unlock()
			return
		}
		_ = relayNotification(r.ctx, msg)
	}
}

func (r *notificationRelay) Stop(dropPending bool) {
	r.stopOnce.Do(func() {
		r.mu.Lock()
		r.closed = true
		if dropPending {
			r.dropRest = true
			r.queue = nil
		}
		done := r.done
		r.cond.Broadcast()
		r.mu.Unlock()
		if done != nil {
			<-done
		}
	})
}

// prepareUpstreamCallContext extends the plain-JSON HTTP write deadline past
// the call's effective timeout, attaches a deadline extender for progress and
// long-call updates, and wires non-blocking downstream SSE notification relay.
func prepareUpstreamCallContext(ctx context.Context, cc *CallContext, client dispatchClient, opts CallOptions) (context.Context, func(dropPending bool)) {
	if effTimeout := firstSet(client.CallSettings().Timeout, opts.Timeout); effTimeout > 0 {
		extendPostWriteDeadline(cc.Context(), time.Now().Add(effTimeout))
	}
	ctx = WithDeadlineExtender(ctx, func(deadline time.Time) {
		extendPostWriteDeadline(cc.Context(), deadline)
	})
	if !canRelayNotification(cc.Context()) {
		return ctx, func(bool) {}
	}
	relay := newNotificationRelay(cc.Context())
	ctx = WithUpstreamNotifications(ctx, relay.Enqueue)
	return ctx, relay.Stop
}

// timeToRefuse is what the caller of a call that reached MaxRequestTimeout needs to get
// the error, before the server stops writing.
const timeToRefuse = 10 * time.Second

// longestLeft is how long cc may still wait for its answer, 0 without a limit.
func (s *Server) longestLeft(cc *CallContext) time.Duration {
	if s.longestCall <= 0 {
		return 0
	}
	return max(s.longestCall-timeToRefuse-time.Since(cc.Timings.Started), 1)
}

// upstreamCallOptions are one call's CallOptions: tool_call_timeout (the
// client prefers the server's own timeout_ms), the caller's progressToken,
// the _meta DecorateUpstream adds, and the client's headers the server
// forwards plus the Mcp-Param-* ones the client regenerates. Nothing else
// of the client's request (its _meta, its other headers) goes upstream; a
// per-call credential is the credential resolver's.
func (s *Server) upstreamCallOptions(cc *CallContext, client dispatchClient, method string) CallOptions {
	opts := CallOptions{Timeout: s.toolTimeout, Longest: s.longestLeft(cc)}
	// Try a tool in the platform waits 45 seconds for the gateway's answer.
	if s.long != nil && method == MethodToolsCall && cc.Principal.Kind != PrincipalAdmin {
		opts.GoOn = func() (time.Duration, func(), string) {
			leave, full := s.long.enter(cc.Principal.OrgID)
			if leave == nil {
				return 0, nil, full
			}
			return longToolTimeout - defaultToolTimeout, leave, ""
		}
	}
	if msg := cc.Message(); msg != nil {
		if tok, ok := wire.MetaOf(msg.Params)[wire.MetaProgressToken]; ok && len(tok) > 0 {
			opts.ProgressToken = string(tok)
		}
	}
	out := &Message{JSONRPC: "2.0", Method: method, Params: json.RawMessage(`{"_meta":{}}`)}
	s.Deps().DecorateUpstream(cc, out)
	if meta := wire.MetaOf(out.Params); len(meta) > 0 {
		opts.Meta = meta
	}
	if r := cc.Request(); r != nil {
		opts.ForwardHeaders = forwardedRequestHeaders(r.Header, client.CallSettings().ForwardHeaders)
	}
	return opts
}

// forwardedRequestHeaders are the client's headers a call hands the
// upstream client: the server's forward_headers and the Mcp-Param-* headers
// (which the client regenerates from the arguments, never copies).
func forwardedRequestHeaders(inbound http.Header, allow []string) http.Header {
	h := wire.Forwarded(inbound, allow)
	for name, vs := range inbound {
		if strings.HasPrefix(http.CanonicalHeaderKey(name), wire.HeaderParamPrefix) {
			h[http.CanonicalHeaderKey(name)] = append([]string(nil), vs...)
		}
	}
	return h
}

// healthyClient returns the registered (static) client of serverID, or
// today's unavailable error when it is missing or unhealthy. A call goes
// through callClient (pool_members.go), which uses it only on the legacy view.
func (s *Server) healthyClient(serverID string) (*Client, *Denial) {
	s.clientsMu.RLock()
	client, ok := s.clients[serverID]
	s.clientsMu.RUnlock()
	if !ok || !client.Healthy() {
		return nil, upstreamUnavailable(serverID)
	}
	return client, nil
}

// upstreamUnavailable is today's answer when the server's client is missing
// or unhealthy.
func upstreamUnavailable(serverID string) *Denial {
	return upstreamError(fmt.Sprintf("upstream server %q is unavailable", serverID), "network")
}

// upstreamError is an upstream_error with today's JSON-RPC code and message
// (metadata.attribution: upstream, network, timeout or gateway).
func upstreamError(message, attribution string) *Denial {
	d := rpcDenial(ErrCodeInternal, "upstream_error", message)
	d.Type = models.ErrTypeUpstream
	d.Metadata = map[string]any{"attribution": attribution}
	return d
}

// upstreamFailure is the in-band upstream_error for a call that failed:
// an upstream JSON-RPC error keeps its code in metadata.upstream_code and in
// _meta["io.futureagi/upstream_error"]; anything else is attributed to the
// network, a timeout or the gateway. Messages are scrubbed of credentials.
func upstreamFailure(cc *CallContext, what string, err error) *Denial {
	var denial *Denial
	if errors.As(err, &denial) {
		return denial
	}
	var limited *ratelimit.Error
	if errors.As(err, &limited) {
		return upstreamRateLimitDenial(limited.RetryAfterSec)
	}
	attribution := upstreamAttribution(err)
	meta := map[string]any{"attribution": attribution}
	message := what + ": " + scrubbed(err)
	if attribution == meter.AttributionGateway {
		message = what + ": the gateway could not take the answer in time; the MCP server may have done what the call asked for"
	}
	var ue *UpstreamError
	if errors.As(err, &ue) {
		meta["upstream_code"] = ue.Code
		message = "upstream error " + strconv.Itoa(ue.Code) + ": " + privacy.RedactCredentials(ue.Message, scrubMarker)
		cc.SetResponseMeta(MetaKeyUpstreamError, map[string]any{"code": ue.Code, "message": privacy.RedactCredentials(ue.Message, scrubMarker)})
	}
	return &Denial{Type: models.ErrTypeUpstream, Code: "upstream_error", Message: message, Metadata: meta}
}

// protocolFailure answers a failed read or prompt as a JSON-RPC error: the
// upstream's own code when it sent one, else -32603.
func protocolFailure(d *Denial) *Denial {
	// Application denials retain their actionable ErrorObject in writeDenialRPC.
	// Only upstream failures use the upstream JSON-RPC code conversion.
	if d.Code != "upstream_error" {
		return d
	}
	d.RPCCode = ErrCodeInternal
	if meta, ok := d.Metadata.(map[string]any); ok {
		if code, ok := meta["upstream_code"].(int); ok {
			d.RPCCode = code
		}
	}
	return d
}

// upstreamAttribution is the in-band attribution of a failed call.
func upstreamAttribution(err error) string {
	var ue *UpstreamError
	var se *HTTPStatusError
	var limited *ratelimit.Error
	switch {
	case answer.HasWaited(err):
		return meter.AttributionGateway
	case errors.Is(err, context.DeadlineExceeded):
		return "timeout"
	case errors.As(err, &limited), errors.As(err, &ue), errors.As(err, &se), errors.Is(err, ErrResultTooLarge),
		errors.Is(err, wire.ErrNoAnswer), errors.Is(err, errSessionNotFound), errors.Is(err, errUndecodable):
		return "upstream"
	}
	return "network"
}

// decodeResult decodes an upstream result; one that does not decode is the
// upstream's fault.
func decodeResult(raw json.RawMessage, v any) error {
	if err := json.Unmarshal(raw, v); err != nil {
		return fmt.Errorf("%w: %w", errUndecodable, err)
	}
	return nil
}

func scrubMarker(string) string { return "[redacted]" }

// scrubbed is err's message with credentials removed (an upstream URL can
// carry one in its query).
func scrubbed(err error) string { return privacy.RedactCredentials(err.Error(), scrubMarker) }

// StaticClientConfig is the ClientConfig of the YAML server id: its own keys
// (the era, the call settings and the stdio environment included) and
// mcp.max_result_bytes. The operator's mcp.stdio defaults are the pool's to
// add (the tenancy's StaticPoolClientConfig, which every static client is built
// through: BuildStaticPool at route setup and the tenancy's static pool).
func StaticClientConfig(id string, sc config.MCPServerConfig, cfg config.MCPConfig) ClientConfig {
	return ClientConfig{
		ServerID:      id,
		URL:           sc.URL,
		Command:       sc.Command,
		Args:          sc.Args,
		TransportType: sc.Transport,
		Auth:          AuthConfig{Type: sc.Auth.Type, Token: sc.Auth.Token, Header: sc.Auth.Header, Key: sc.Auth.Key},
		ToolsCacheTTL: sc.ToolsCacheTTL,
		Era:           sc.Era,
		Call: CallSettings{
			Timeout:        time.Duration(sc.TimeoutMS) * time.Millisecond,
			ForwardHeaders: sc.ForwardHeaders,
			MaxResultBytes: cfg.MaxResultBytes,
		},
		Env:         sc.Env,
		EnvFromHost: sc.EnvFromHost,
	}
}
