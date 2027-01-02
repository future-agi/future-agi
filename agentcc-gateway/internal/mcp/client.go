package mcp

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"slices"
	"strconv"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp/contentpolicy"
	"github.com/futureagi/agentcc-gateway/internal/mcp/upstream/ratelimit"
	"github.com/futureagi/agentcc-gateway/internal/mcp/upstream/wire"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/privacy"
)

var errClientClosed = errors.New("client closed")

// Client manages a connection to a single upstream MCP server:
// the connection's lifecycle, then the protocol on it (era detection, the
// legacy session or the stateless 2026 era, every list page, list refreshes)
// and the calls, raw for pass-through.
// rpcFailureError records a JSON-RPC error returned by an upstream MCP server.
type rpcFailureError struct {
	method  string
	code    int
	message string
}

func (e *rpcFailureError) Error() string {
	return fmt.Sprintf("%s error: %s", e.method, e.message)
}

// upstreamLogAttrs is an upstream MCP failure for the operator's log: its class,
// its status or code, and how it failed in the gateway's words.
func upstreamLogAttrs(err error) []any {
	if err == nil {
		return nil
	}
	var statusErr *HTTPStatusError
	if errors.As(err, &statusErr) {
		return []any{
			"error_class", "http_status",
			"status", statusErr.Status,
			"error", loggedFailure(err),
		}
	}
	var rpcErr *rpcFailureError
	if errors.As(err, &rpcErr) {
		return []any{
			"error_class", "rpc_error",
			"rpc_code", rpcErr.code,
			"error", loggedFailure(err),
		}
	}
	return []any{
		"error_class", "transport",
		"error", loggedFailure(err),
	}
}

type Client struct {
	serverID  string
	transport Transport                  // read with currentTransport; tests set it before use
	tmu       sync.RWMutex               // guards transport
	tools     atomic.Pointer[[]Tool]     // cached tool list (lock-free reads)
	resources atomic.Pointer[[]Resource] // cached resource list
	prompts   atomic.Pointer[[]Prompt]   // cached prompt list
	healthy   atomic.Bool
	mu        sync.Mutex // serializes connect, reconnect and close
	closed    atomic.Bool

	// life is cancelled only by Close. A transport's health loop and every
	// reconnect run under it; a stdio child lives until its transport closes.
	life         context.Context
	stopLife     context.CancelFunc
	stopMonitors context.CancelFunc // ends the current transport's loops; under mu
	reconnecting atomic.Bool

	// The reconnect backoff persists across reconnects: a
	// server that dies right after each handshake is retried ever more
	// slowly, and the delay resets only after a connection has lasted
	// reconnectResetAfter.
	reconnectBase  time.Duration // the first delay; tests shorten it
	pingTimeout    time.Duration // bounds one health ping; tests shorten it
	now            func() time.Time
	inFlight       atomic.Int64  // active tools/call, resources/read, prompts/get calls
	lastActivity   atomic.Int64  // unix nanos of last valid upstream response or notification
	activitySeq    atomic.Uint64 // monotonic count of valid upstream responses/notifications
	silentTimeouts atomic.Int64  // consecutive call timeouts with no intervening upstream activity
	silenceMu      sync.Mutex    // leaf lock guarding activeLimits, nextCallToken and recentMaxLimit
	activeLimits   map[uint64]time.Duration
	nextCallToken  uint64
	recentMaxLimit time.Duration
	backoffMu      sync.Mutex
	backoff        time.Duration // the next delay; 0 = reconnectBase
	installedAt    time.Time     // when the current transport was installed

	ids       atomic.Int64 // request ids, unique for the client's lifetime
	stderrCut atomic.Int64 // stdio stderr lines cut to the cap, across reconnects

	era      atomic.Pointer[string]       // the negotiated protocol version
	settings atomic.Pointer[CallSettings] // the server's per-call settings
	tokens   *wire.Tokens                 // progress tokens of the calls in flight
	answers  atomic.Int32                 // answers to the server's own requests being sent
	reinitMu sync.Mutex                   // one re-initialize at a time
	listMu   sync.Mutex                   // one list refresh at a time
	refresh  chan struct{}                // a coalesced list refresh request

	onToolsChanged atomic.Pointer[func(serverID string, tools []Tool)]
	onListsRead    atomic.Pointer[func()]
	// toolsCacheTTL is the config's, or what SetToolsCacheTTL gave since then.
	toolsCacheTTL atomic.Int64
	newTTL        chan struct{}

	cfg ClientConfig
	// fault is why the client does not serve as it should (Fault).
	fault atomic.Pointer[error]
}

// ClientConfig holds configuration for an MCP client connection.
type ClientConfig struct {
	// Lifetime, when set, owns construction, background I/O and the connection.
	// Unlike Connect's context it remains attached after the handshake.
	Lifetime      context.Context
	ServerID      string
	URL           string   // the endpoint, used exactly as configured
	Command       string   // for stdio transport
	Args          []string // for stdio transport
	TransportType string   // "http" (Streamable HTTP), "sse" (2024-11-05 HTTP+SSE) or "stdio"
	Auth          AuthConfig
	PingInterval  time.Duration
	// ToolsCacheTTL is how often the lists are refreshed besides on the
	// upstream's list_changed (tools_cache_ttl_seconds).
	ToolsCacheTTL time.Duration

	// Era pins the upstream's MCP revision: "" or "auto" detects it
	// (server/discover, then initialize); 2026-07-28 is the stateless era;
	// any other revision initializes with it. "sse" is always 2024-11-05.
	Era string
	// Dialer opens HTTP connections: the factory sets the SSRF guard from
	// Deps.Dialer; nil is a plain net.Dialer.
	Dialer Dialer
	// RuntimeClient, set by the factory only for a server the catalog
	// declares as a connectors-runtime server (catalog_ref's futureagi-rest
	// provider, URL exactly <runtime>/<app>/mcp), makes the HTTP client for
	// URL that may dial the runtime for that URL alone. nil: the Dialer's
	// ordinary client, which refuses private egress.
	RuntimeClient func(timeout time.Duration, endpoint string, sensitive ...string) *http.Client
	// CatalogRef is the connector catalog record the server was added from.
	CatalogRef string
	// Call are the server's per-call settings.
	Call CallSettings

	// The stdio child's environment is built from these alone: BaseEnv names
	// copied from the host (nil = DefaultStdioBaseEnv(); empty = none), then
	// EnvFromHost names, then Env values.
	Env         map[string]string
	EnvFromHost []string
	BaseEnv     []string

	Launcher           StdioLauncher     // nil = the local launcher
	StdioGrace         time.Duration     // after stdin closes, before SIGTERM; <= 0 = 5 s
	MaxMessageBytes    int               // largest stdio message; <= 0 = 16 MiB
	StderrMaxLineBytes int               // stderr lines are cut to this; <= 0 = 1,024
	StderrRedactor     *privacy.Redactor // the operator's log redactor, applied after the credential patterns
}

// CallSettings are an upstream server's per-call settings.
type CallSettings struct {
	// Timeout bounds one call (the server's timeout_ms); 0 takes the
	// caller's CallOptions.Timeout (tool_call_timeout).
	Timeout time.Duration
	// TimeoutDefault: nobody set Timeout, so a call may go on after it (CallOptions.GoOn).
	TimeoutDefault bool
	// ForwardHeaders are the inbound headers copied upstream
	// (forward_headers); config.ForwardHeaderRefused names never are.
	ForwardHeaders []string
	// MaxResultBytes bounds one answer (mcp.max_result_bytes); 0 takes
	// DefaultMaxResultBytes.
	MaxResultBytes int64
}

// DefaultMaxResultBytes is mcp.max_result_bytes' default.
const DefaultMaxResultBytes = 8 << 20

const (
	defaultPingInterval         = 30 * time.Second
	defaultInFlightSilenceLimit = 3 * defaultPingInterval
	defaultToolsCacheTTL        = 5 * time.Minute
)

// NewClient creates a new MCP client for an upstream server.
func NewClient(cfg ClientConfig) *Client {
	if cfg.PingInterval <= 0 {
		cfg.PingInterval = defaultPingInterval
	}
	if cfg.ToolsCacheTTL <= 0 {
		cfg.ToolsCacheTTL = defaultToolsCacheTTL
	}
	if cfg.BaseEnv == nil {
		cfg.BaseEnv = DefaultStdioBaseEnv()
	}
	if cfg.Launcher == nil {
		cfg.Launcher = LocalStdioLauncher{}
	}
	if cfg.StdioGrace <= 0 {
		cfg.StdioGrace = DefaultStdioGrace
	}
	if cfg.MaxMessageBytes <= 0 {
		cfg.MaxMessageBytes = DefaultStdioMaxMessageBytes
	}
	if cfg.StderrMaxLineBytes <= 0 {
		cfg.StderrMaxLineBytes = DefaultStdioStderrMaxLineBytes
	}

	c := &Client{
		serverID:      cfg.ServerID,
		cfg:           cfg,
		reconnectBase: time.Second,
		pingTimeout:   10 * time.Second,
		now:           time.Now,
		tokens:        wire.NewTokens(),
		refresh:       make(chan struct{}, 1),
		newTTL:        make(chan struct{}, 1),
	}
	c.toolsCacheTTL.Store(int64(cfg.ToolsCacheTTL))
	c.SetCallSettings(cfg.Call)
	parent := cfg.Lifetime
	if parent == nil {
		parent = context.Background()
	}
	c.life, c.stopLife = context.WithCancel(parent)
	if cfg.Lifetime != nil {
		context.AfterFunc(c.life, func() { _ = c.Close() })
	}
	return c
}

// SetCallSettings replaces the server's per-call settings; calls already
// sent keep theirs.
func (c *Client) SetCallSettings(s CallSettings) {
	if s.MaxResultBytes <= 0 {
		s.MaxResultBytes = DefaultMaxResultBytes
	}
	s.ForwardHeaders = append([]string(nil), s.ForwardHeaders...)
	c.settings.Store(&s)
}

// CallSettings returns the server's per-call settings.
func (c *Client) CallSettings() CallSettings { return *c.settings.Load() }

func (c *Client) clockNow() time.Time {
	if c.now != nil {
		return c.now()
	}
	return time.Now()
}

func (c *Client) recordActivity() {
	c.lastActivity.Store(c.clockNow().UnixNano())
	c.activitySeq.Add(1)
	c.silentTimeouts.Store(0)
	c.silenceMu.Lock()
	c.recentMaxLimit = 0
	c.silenceMu.Unlock()
}

func (c *Client) callSilenceLimit(ctx context.Context, settings CallSettings, opts CallOptions) time.Duration {
	if timeout := firstSet(settings.Timeout, opts.Timeout); timeout > 0 {
		return timeout
	}
	if opts.Longest > 0 {
		return opts.Longest
	}
	if dl, ok := ctx.Deadline(); ok {
		if rem := dl.Sub(c.clockNow()); rem > 0 {
			return min(rem, defaultInFlightSilenceLimit)
		}
	}
	return defaultInFlightSilenceLimit
}

func (c *Client) enterCall(limit time.Duration) uint64 {
	if limit <= 0 {
		limit = defaultInFlightSilenceLimit
	}
	c.silenceMu.Lock()
	c.nextCallToken++
	tok := c.nextCallToken
	if c.activeLimits == nil {
		c.activeLimits = make(map[uint64]time.Duration)
	}
	c.activeLimits[tok] = limit
	if limit > c.recentMaxLimit {
		c.recentMaxLimit = limit
	}
	c.silenceMu.Unlock()
	c.inFlight.Add(1)
	return tok
}

func (c *Client) extendCallSilence(tok uint64, limit time.Duration) {
	if limit <= 0 {
		return
	}
	c.silenceMu.Lock()
	if cur, ok := c.activeLimits[tok]; ok && limit > cur {
		c.activeLimits[tok] = limit
	}
	if limit > c.recentMaxLimit {
		c.recentMaxLimit = limit
	}
	c.silenceMu.Unlock()
}

func (c *Client) leaveCall(tok uint64) {
	c.inFlight.Add(-1)
	c.silenceMu.Lock()
	delete(c.activeLimits, tok)
	c.silenceMu.Unlock()
}

func (c *Client) inFlightDeferLimit() time.Duration {
	c.silenceMu.Lock()
	var limit time.Duration
	for _, d := range c.activeLimits {
		if d > limit {
			limit = d
		}
	}
	if limit == 0 {
		limit = c.recentMaxLimit
	}
	c.silenceMu.Unlock()
	if limit <= 0 {
		limit = defaultInFlightSilenceLimit
	}
	if c.cfg.PingInterval > 0 {
		limit += c.cfg.PingInterval
	}
	return limit
}

func (c *Client) canDeferInFlight() bool {
	if c.inFlight.Load() <= 0 || c.silentTimeouts.Load() > 0 {
		return false
	}
	last := c.lastActivity.Load()
	if last <= 0 {
		return true
	}
	return c.clockNow().Sub(time.Unix(0, last)) < c.inFlightDeferLimit()
}

func (c *Client) recordCallTimeout(t Transport, activityBefore uint64, timeout time.Duration, err error) {
	if err == nil || !errors.Is(err, context.DeadlineExceeded) || answer.HasWaited(err) {
		return
	}
	if c.currentTransport() != t {
		return
	}
	silent := c.activitySeq.Load() == activityBefore
	if !silent && timeout > 0 {
		if last := c.lastActivity.Load(); last > 0 && c.clockNow().Sub(time.Unix(0, last)) >= timeout {
			silent = true
		}
	}
	if silent {
		c.silentTimeouts.Add(1)
	}
}

// Connect establishes the connection, performs the MCP handshake, and
// discovers tools. ctx bounds the handshake only: a stdio child keeps running
// after it ends, until Close.
func (c *Client) Connect(ctx context.Context) error {
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	defer context.AfterFunc(c.life, cancel)() // Close aborts a handshake in flight
	if c.life.Err() != nil {
		cancel()
	}

	c.mu.Lock()
	defer c.mu.Unlock()
	if c.closed.Load() {
		return errClientClosed
	}
	t, err := c.dial(ctx)
	if err != nil {
		return err
	}
	c.install(t)
	slog.Info("mcp client connected", "server", c.serverID, "era", c.Era(), "tools", c.ToolCount())
	return nil
}

// dial starts a transport and runs the handshake on it; on any failure the
// transport is closed, so no stdio child outlives a failed connect.
func (c *Client) dial(ctx context.Context) (Transport, error) {
	t, err := c.createTransport(ctx)
	if err != nil {
		return nil, fmt.Errorf("create transport: %w", err)
	}
	if err := c.handshake(ctx, t); err != nil {
		t.Close()
		return nil, err
	}
	if c.closed.Load() {
		t.Close()
		return nil, errClientClosed
	}
	return t, nil
}

// handshake settles the era (client_era.go) and stages discovery; nothing is
// published to the client's catalog until the handshake succeeds.
func (c *Client) handshake(ctx context.Context, t Transport) error {
	if err := c.negotiate(ctx, t); err != nil {
		return err
	}
	c.listMu.Lock()
	defer c.listMu.Unlock()

	var tools []Tool
	raw, toolsErr := c.listAll(ctx, t, MethodToolsList, "tools")
	if toolsErr == nil {
		if tools, toolsErr = decodeList[Tool](raw); toolsErr != nil {
			toolsErr = fmt.Errorf("decode tools/list: %w", toolsErr)
		}
	}
	if toolsErr != nil {
		slog.Warn("tool discovery failed", append([]any{"server", c.serverID}, upstreamLogAttrs(toolsErr)...)...)
	}

	var resources []Resource
	resourcesOK := false
	if raw, err := c.listAll(ctx, t, MethodResourcesList, "resources"); err != nil {
		slog.Debug("resource discovery failed (may not be supported)", append([]any{"server", c.serverID}, upstreamLogAttrs(err)...)...)
	} else if decoded, err := decodeList[Resource](raw); err != nil {
		slog.Debug("resource discovery failed (may not be supported)", append([]any{"server", c.serverID}, upstreamLogAttrs(fmt.Errorf("decode resources/list: %w", err))...)...)
	} else {
		resources, resourcesOK = decoded, true
	}

	var prompts []Prompt
	promptsOK := false
	if raw, err := c.listAll(ctx, t, MethodPromptsList, "prompts"); err != nil {
		slog.Debug("prompt discovery failed (may not be supported)", append([]any{"server", c.serverID}, upstreamLogAttrs(err)...)...)
	} else if decoded, err := decodeList[Prompt](raw); err != nil {
		slog.Debug("prompt discovery failed (may not be supported)", append([]any{"server", c.serverID}, upstreamLogAttrs(fmt.Errorf("decode prompts/list: %w", err))...)...)
	} else {
		prompts, promptsOK = decoded, true
	}

	if c.cfg.TransportType == "stdio" && ctx.Err() != nil {
		return fmt.Errorf("stdio discovery: %w", ctx.Err())
	}
	if c.closed.Load() {
		return errClientClosed
	}
	if err := transportErr(t); err != nil {
		return err
	}

	if resourcesOK {
		c.resources.Store(&resources)
	}
	if promptsOK {
		c.prompts.Store(&prompts)
	}
	c.toolsListed(ctx, toolsErr)
	if toolsErr == nil {
		old := c.tools.Swap(&tools)
		if old == nil || !sameRaw(*old, tools, func(t Tool) []byte { return t.Raw }) {
			if fn := c.onToolsChanged.Load(); fn != nil {
				(*fn)(c.serverID, CloneToolList(tools))
			}
		}
	}
	return nil
}

// listsRead tells whoever keeps a copy of the lists (SetOnListsRead).
func (c *Client) listsRead() {
	if fn := c.onListsRead.Load(); fn != nil {
		(*fn)()
	}
}

// transportErr is why t stopped on its own, for a transport that can tell.
func transportErr(t Transport) error {
	if s, ok := t.(interface{ Err() error }); ok {
		return s.Err()
	}
	return nil
}

// install makes t the client's transport, closes the one it replaces and
// starts t's loops: health, list refresh and the notification stream.
// Called with c.mu held.
func (c *Client) install(t Transport) {
	if c.stopMonitors != nil {
		c.stopMonitors()
	}
	c.tmu.Lock()
	old := c.transport
	c.transport = t
	c.tmu.Unlock()
	if old != nil && old != t {
		old.Close()
	}

	monitors, stop := context.WithCancel(c.life)
	c.stopMonitors = stop
	c.backoffMu.Lock()
	c.installedAt = time.Now()
	c.backoffMu.Unlock()
	c.lastActivity.Store(c.clockNow().UnixNano())
	c.silentTimeouts.Store(0)
	c.silenceMu.Lock()
	c.recentMaxLimit = 0
	c.silenceMu.Unlock()
	c.healthy.Store(true)
	go c.healthLoop(monitors, t)
	go c.refreshLoop(monitors, t)
	go c.listenLoop(monitors, t)

	// t may have stopped between the handshake and the swap, before
	// transportStopped could see it as current.
	if err := transportErr(t); err != nil {
		c.transportStopped(t, err)
	}
	c.listsRead()
}

func (c *Client) currentTransport() Transport {
	c.tmu.RLock()
	defer c.tmu.RUnlock()
	return c.transport
}

// newID returns a request id no other request of this client has used: the
// id an upstream sees is always the client's own, never a caller's.
func (c *Client) newID() json.RawMessage {
	return json.RawMessage(strconv.FormatInt(c.ids.Add(1), 10))
}

// readyTransport is the transport for a call, or an error when the client
// cannot take one.
func (c *Client) readyTransport() (Transport, error) {
	if c.closed.Load() {
		return nil, errClientClosed
	}
	t := c.currentTransport()
	if t == nil || !c.healthy.Load() {
		return nil, fmt.Errorf("server %s is unhealthy", c.serverID)
	}
	return t, nil
}

// CallTool forwards a tool call to the upstream server. An upstream JSON-RPC
// error comes back as an isError result carrying its message.
func (c *Client) CallTool(ctx context.Context, name string, args map[string]interface{}) (*ToolCallResult, error) {
	t, err := c.readyTransport()
	if err != nil {
		return nil, err
	}
	callTok := c.enterCall(c.callSilenceLimit(ctx, c.CallSettings(), CallOptions{}))
	defer c.leaveCall(callTok)
	activityBefore := c.activitySeq.Load()
	params, err := json.Marshal(ToolCallParams{Name: name, Arguments: args})
	if err != nil {
		return nil, err
	}
	resp, err := c.exchange(ctx, t, MethodToolsCall, params, sendOptions{}, mirrorInput{schema: c.toolSchema(name)})
	if err != nil {
		c.recordCallTimeout(t, activityBefore, 0, err)
		return nil, fmt.Errorf("tools/call: %w", err)
	}
	if resp.Error != nil {
		return nil, fmt.Errorf("tools/call: %s", resp.Error.Message)
	}

	selected, err := contentpolicy.SelectResult(resp.Result, contentpolicy.ByteLimit(c.CallSettings().MaxResultBytes, 0))
	if err != nil {
		return nil, contentTransportError(err)
	}
	var result ToolCallResult
	if err := json.Unmarshal(resp.Result, &result); err != nil {
		return nil, fmt.Errorf("decode tools/call result: %w", err)
	}
	result.Content = nil
	if rawContent, ok := selected["content"]; ok {
		if err := json.Unmarshal(rawContent, &result.Content); err != nil {
			return nil, fmt.Errorf("decode tools/call content: %w", err)
		}
	}
	return &result, nil
}

// ReadResource reads a specific resource from the upstream server.
func (c *Client) ReadResource(ctx context.Context, uri string) (*ReadResourceResult, error) {
	t, err := c.readyTransport()
	if err != nil {
		return nil, fmt.Errorf("server %s is unavailable", c.serverID)
	}
	callTok := c.enterCall(c.callSilenceLimit(ctx, c.CallSettings(), CallOptions{}))
	defer c.leaveCall(callTok)
	activityBefore := c.activitySeq.Load()
	params, _ := json.Marshal(ReadResourceParams{URI: uri})
	resp, err := c.exchange(ctx, t, MethodResourcesRead, params, sendOptions{}, mirrorInput{})
	if err != nil {
		c.recordCallTimeout(t, activityBefore, 0, err)
		return nil, err
	}
	if resp.Error != nil {
		return nil, fmt.Errorf("resources/read: %s", resp.Error.Message)
	}
	selected, err := contentpolicy.SelectResult(resp.Result, contentpolicy.ByteLimit(c.CallSettings().MaxResultBytes, 0))
	if err != nil {
		return nil, contentTransportError(err)
	}
	var result ReadResourceResult
	if err := json.Unmarshal(resp.Result, &result); err != nil {
		return nil, fmt.Errorf("decode resources/read: %w", err)
	}
	result.Contents = nil
	if rawContents, ok := selected["contents"]; ok {
		if err := json.Unmarshal(rawContents, &result.Contents); err != nil {
			return nil, fmt.Errorf("decode resources/read contents: %w", err)
		}
	}
	return &result, nil
}

// GetPrompt gets a prompt from the upstream server.
func (c *Client) GetPrompt(ctx context.Context, name string, arguments map[string]string) (*GetPromptResult, error) {
	t, err := c.readyTransport()
	if err != nil {
		return nil, fmt.Errorf("server %s is unavailable", c.serverID)
	}
	callTok := c.enterCall(c.callSilenceLimit(ctx, c.CallSettings(), CallOptions{}))
	defer c.leaveCall(callTok)
	activityBefore := c.activitySeq.Load()
	params, _ := json.Marshal(GetPromptParams{Name: name, Arguments: arguments})
	resp, err := c.exchange(ctx, t, MethodPromptsGet, params, sendOptions{}, mirrorInput{})
	if err != nil {
		c.recordCallTimeout(t, activityBefore, 0, err)
		return nil, err
	}
	if resp.Error != nil {
		return nil, fmt.Errorf("prompts/get: %s", resp.Error.Message)
	}
	selected, err := contentpolicy.SelectResult(resp.Result, contentpolicy.ByteLimit(c.CallSettings().MaxResultBytes, 0))
	if err != nil {
		return nil, contentTransportError(err)
	}
	var result GetPromptResult
	if err := json.Unmarshal(resp.Result, &result); err != nil {
		return nil, fmt.Errorf("decode prompts/get: %w", err)
	}
	result.Messages = nil
	if rawMessages, ok := selected["messages"]; ok {
		if err := json.Unmarshal(rawMessages, &result.Messages); err != nil {
			return nil, fmt.Errorf("decode prompts/get messages: %w", err)
		}
	}
	return &result, nil
}

// Tools returns the cached tool list.
func (c *Client) Tools() []Tool {
	p := c.tools.Load()
	if p == nil {
		return nil
	}
	return CloneToolList(*p)
}

// ToolCount returns the number of cached tools.
func (c *Client) ToolCount() int {
	p := c.tools.Load()
	if p == nil {
		return 0
	}
	return len(*p)
}

// Resources returns the cached resource list.
func (c *Client) Resources() []Resource {
	p := c.resources.Load()
	if p == nil {
		return nil
	}
	return cloneResourceList(*p)
}

// Prompts returns the cached prompt list.
func (c *Client) Prompts() []Prompt {
	p := c.prompts.Load()
	if p == nil {
		return nil
	}
	return clonePromptList(*p)
}

// toolSchema is the cached inputSchema of an upstream tool, or nil.
func (c *Client) toolSchema(name string) json.RawMessage {
	for _, t := range c.Tools() {
		if t.Name == name {
			return t.InputSchema
		}
	}
	return nil
}

// ServerID returns the server identifier.
func (c *Client) ServerID() string {
	return c.serverID
}

// Healthy returns whether the upstream server is healthy.
func (c *Client) Healthy() bool {
	return c.healthy.Load() && !c.closed.Load()
}

// StderrLinesCut is how many stdio stderr lines were cut to the cap, across
// every reconnect.
func (c *Client) StderrLinesCut() int64 {
	return c.stderrCut.Load()
}

// SetOnToolsChanged sets a callback for when the tool list changes: a
// refresh (list_changed, the TTL, a reconnect) that found a different list.
func (c *Client) SetOnToolsChanged(fn func(serverID string, tools []Tool)) {
	c.onToolsChanged.Store(&fn)
}

// Close disconnects from the upstream server. For a stdio server it returns
// once the child has gone (the transport's shutdown ladder).
func (c *Client) Close() error {
	if c.closed.Swap(true) {
		return nil
	}
	c.healthy.Store(false)
	if c.stopLife != nil {
		c.stopLife() // ends the loops and any reconnect, aborts a handshake
	}
	c.mu.Lock()
	c.tmu.Lock()
	t := c.transport
	c.tmu.Unlock()
	c.mu.Unlock()
	if t != nil {
		return t.Close()
	}
	return nil
}

// transportStopped is a stdio or HTTP+SSE transport's report that it stopped
// on its own (the child exited, the stream ended, a message over the limit).
// Only the current transport counts; one still being dialled fails its
// handshake instead.
func (c *Client) transportStopped(t Transport, cause error) {
	if c.closed.Load() || c.currentTransport() != t {
		return
	}
	c.healthy.Store(false)
	c.fault.Store(&cause)
	slog.Warn("mcp upstream stopped; reconnecting", append([]any{"server", c.serverID}, upstreamLogAttrs(cause)...)...)
	c.startReconnect()
}

func (c *Client) startReconnect() {
	if c.reconnecting.CompareAndSwap(false, true) {
		go c.reconnect()
	}
}

// healthLoop checks t until its monitors end (ping, or server/discover on
// the 2026 era, which has no ping); three failures in a row mark the client
// unhealthy and start a reconnect.
func (c *Client) healthLoop(ctx context.Context, t Transport) {
	ticker := time.NewTicker(c.cfg.PingInterval)
	defer ticker.Stop()

	if c.lastActivity.Load() <= 0 {
		c.lastActivity.Store(c.clockNow().UnixNano())
	}
	serialized := c.cfg.TransportType == "stdio" || c.cfg.TransportType == "sse"
	failures := 0
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
		if c.canDeferInFlight() {
			if serialized {
				// Serialized transports (stdio, 2024-11-05 HTTP+SSE) may not
				// answer pings while executing a long call. Defer pings only
				// while no call has silently timed out and upstream silence
				// stays within the active call silence budget; process exit or
				// SSE EOF still reports immediately via transportStopped.
				failures = 0
				continue
			}
			if last := c.lastActivity.Load(); last > 0 && c.clockNow().Sub(time.Unix(0, last)) < c.cfg.PingInterval && c.Fault() == nil {
				failures = 0
				continue
			}
		}
		pingActivity := c.activitySeq.Load()
		pingTimeout := c.pingTimeout
		if pingTimeout <= 0 {
			pingTimeout = 10 * time.Second
		}
		pingCtx, cancel := context.WithTimeout(ctx, pingTimeout)
		err := c.ping(pingCtx, t)
		pingTimedOut := pingCtx.Err() == context.DeadlineExceeded
		cancel()
		if ctx.Err() != nil {
			return
		}
		if err == nil || errors.Is(err, errPingRefused) {
			c.recordActivity()
			failures = 0
			// The server is there, and may not take the credential any more. Its
			// tool list tells, and tells when it is right again.
			if err != nil || c.Fault() != nil {
				c.relistTools(ctx, t)
			}
			continue
		}
		if c.activitySeq.Load() != pingActivity {
			failures = 0
			continue
		}
		if c.canDeferInFlight() && (pingTimedOut || errors.Is(err, context.DeadlineExceeded)) {
			failures = 0
			continue
		}
		failures++
		slog.Warn("mcp ping failed", append([]any{"server", c.serverID, "failures", failures}, upstreamLogAttrs(err)...)...)
		if failures >= 3 {
			c.healthy.Store(false)
			c.fault.Store(&err)
			slog.Error("mcp server marked unhealthy", "server", c.serverID)
			c.startReconnect()
			return
		}
	}
}

// Reconnect backoff bounds.
const (
	reconnectMaxBackoff = 60 * time.Second
	reconnectResetAfter = time.Minute
)

// nextBackoff is the delay before the next reconnect attempt: it doubles on
// every attempt, across reconnects, up to reconnectMaxBackoff, and starts
// again from reconnectBase only once a connection lasted reconnectResetAfter.
func (c *Client) nextBackoff() time.Duration {
	c.backoffMu.Lock()
	defer c.backoffMu.Unlock()
	if c.backoff == 0 || (!c.installedAt.IsZero() && time.Since(c.installedAt) >= reconnectResetAfter) {
		c.backoff = c.reconnectBase
	}
	c.installedAt = time.Time{}
	d := c.backoff
	c.backoff = min(2*d, reconnectMaxBackoff)
	return d
}

// reconnect re-establishes the connection with exponential backoff until it
// succeeds or the client closes.
func (c *Client) reconnect() {
	for attempt := 1; ; attempt++ {
		backoff := c.nextBackoff()
		slog.Info("mcp reconnecting", "server", c.serverID, "attempt", attempt, "backoff", backoff)
		timer := time.NewTimer(backoff)
		select {
		case <-c.life.Done():
			timer.Stop()
			c.reconnecting.Store(false)
			return
		case <-timer.C:
		}
		if c.redial() {
			return
		}
	}
}

// redial replaces the transport; false means try again later. The 30 s
// context bounds the handshake only, as Connect's does.
func (c *Client) redial() bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.closed.Load() {
		c.reconnecting.Store(false)
		return true
	}
	if c.stopMonitors != nil {
		c.stopMonitors()
	}
	// Close the old transport first, so its stdio server is gone before the
	// new one starts.
	if old := c.currentTransport(); old != nil {
		old.Close()
	}

	ctx, cancel := context.WithTimeout(c.life, 30*time.Second)
	defer cancel()
	t, err := c.dial(ctx)
	if err != nil {
		c.fault.Store(&err)
		slog.Warn("mcp reconnect failed", append([]any{"server", c.serverID}, upstreamLogAttrs(err)...)...)
		return false
	}
	// Cleared before install, so a transport dead on arrival reconnects again.
	c.reconnecting.Store(false)
	c.install(t)
	slog.Info("mcp reconnected", "server", c.serverID, "tools", c.ToolCount())
	return true
}

func (c *Client) createTransport(ctx context.Context) (Transport, error) {
	maxBytes := c.CallSettings().MaxResultBytes
	dialer := c.cfg.Dialer
	if c.cfg.RuntimeClient != nil {
		dialer = runtimeDialer{Dialer: dialer, url: c.cfg.URL, make: c.cfg.RuntimeClient}
	}
	switch c.cfg.TransportType {
	case "stdio":
		return c.startStdio(ctx)
	case "sse":
		t := newSSETransport(c.cfg.URL, c.cfg.Auth, dialer, maxBytes)
		t.onMessage = c.handleMessage
		t.onDead = func(err error) { c.transportStopped(t, err) }
		if err := t.Start(ctx); err != nil {
			return nil, err
		}
		return t, nil
	default: // "http" or empty
		t := newHTTPTransport(c.cfg.URL, c.cfg.Auth, dialer, maxBytes)
		t.onMessage = c.handleMessage
		return t, nil
	}
}

func (c *Client) startStdio(ctx context.Context) (*StdioTransport, error) {
	cfg := c.cfg
	spec := StdioSpec{
		ServerID: c.serverID,
		Command:  cfg.Command,
		Args:     cfg.Args,
		Env:      buildStdioEnv(cfg.BaseEnv, cfg.EnvFromHost, cfg.Env),
	}
	t := newStdioTransport(spec, stdioOptions{
		launcher:        cfg.Launcher,
		grace:           cfg.StdioGrace,
		termWait:        stdioTermWait,
		maxMessageBytes: cfg.MaxMessageBytes,
		stderrMaxLine:   cfg.StderrMaxLineBytes,
		stderrRedactor:  cfg.StderrRedactor,
		stderrCut:       &c.stderrCut,
		onMessage:       c.handleMessage,
	})
	t.opts.onDead = func(err error) { c.transportStopped(t, err) }
	if err := t.Start(ctx); err != nil {
		return nil, err
	}
	return t, nil
}

// --- The protocol: era, session, requests --------------------------------------

// gatewayClientInfo is how the gateway introduces itself upstream.
var gatewayClientInfo = Implementation{Name: "agentcc-gateway", Version: "1.0.0"}

// List-change notifications besides tools' (types.go names that one).
const (
	methodResourcesListChanged = "notifications/resources/list_changed"
	methodPromptsListChanged   = "notifications/prompts/list_changed"
)

// Era is the protocol version negotiated with the upstream ("" before the
// handshake). It is cached per server and re-probed on -32022.
func (c *Client) Era() string {
	if v := c.era.Load(); v != nil {
		return *v
	}
	return ""
}

func (c *Client) is2026() bool { return c.Era() == wire.Version2026 }

// useEra records the negotiated version; an HTTP transport sends it as
// MCP-Protocol-Version on every later request.
func (c *Client) useEra(t Transport, v string) {
	c.era.Store(&v)
	if h, ok := t.(*HTTPTransport); ok {
		h.setVersion(v)
	}
}

// negotiate settles the era: a configured one skips detection; otherwise
// server/discover with the 2026 _meta, and any answer that is not 2026-shaped
// falls back to initialize with the newest 2025 revision. transport "sse" is
// always 2024-11-05.
func (c *Client) negotiate(ctx context.Context, t Transport) error {
	era := c.cfg.Era
	switch {
	case c.cfg.TransportType == "sse":
		return c.initialize(ctx, t, wire.VersionHTTPSSE)
	case era == wire.Version2026:
		c.useEra(t, era)
		return nil
	case era != "" && era != "auto":
		return c.initialize(ctx, t, era)
	}
	ok, limited := c.probeDiscover(ctx, t)
	switch {
	case limited != nil:
		// A throttled probe says nothing about the era: answer the hint
		// rather than sending initialize to an upstream that just refused.
		return limited
	case ok:
		c.useEra(t, wire.Version2026)
		return nil
	}
	return c.initialize(ctx, t, ProtocolVersion)
}

// discoverTimeout bounds the era probe, so an older server that never
// answers an unknown method leaves the connect time for initialize.
const discoverTimeout = 10 * time.Second

// probeDiscover asks server/discover as a 2026-07-28 client would, and
// reports whether the answer was 2026-shaped, or the upstream's throttle when
// server/discover itself was rate limited (nil otherwise).
func (c *Client) probeDiscover(ctx context.Context, t Transport) (bool, *ratelimit.Error) {
	ctx, cancel := context.WithTimeout(ctx, discoverTimeout)
	defer cancel()
	info, _ := json.Marshal(gatewayClientInfo)
	params, err := wire.SetMeta(nil, wire.RequestMeta(info))
	if err != nil {
		return false, nil
	}
	msg := &Message{JSONRPC: "2.0", ID: c.newID(), Method: MethodServerDiscover, Params: params}
	h := http.Header{}
	h.Set("MCP-Protocol-Version", wire.Version2026)
	h.Set(wire.HeaderMethod, MethodServerDiscover)
	resp, err := c.send(ctx, t, msg, sendOptions{header: h})
	var limited *ratelimit.Error
	if errors.As(err, &limited) {
		return false, limited
	}
	return err == nil && resp != nil && resp.Error == nil && wire.Supports2026(resp.Result), nil
}

// initialize runs the legacy handshake with version and records the version
// the server chose; on HTTP it starts a new session (the initialize carries
// no session id, and the answer's replaces the old one, which requests in
// flight keep until then).
func (c *Client) initialize(ctx context.Context, t Transport, version string) error {
	params, _ := json.Marshal(InitializeParams{ProtocolVersion: version, Capabilities: ClientCapabilities{}, ClientInfo: gatewayClientInfo})
	resp, err := c.send(ctx, t, &Message{JSONRPC: "2.0", ID: c.newID(), Method: MethodInitialize, Params: params}, sendOptions{})
	if err != nil {
		return AtStep(MethodInitialize, err)
	}
	if resp.Error != nil {
		return &rpcFailureError{method: "initialize", code: resp.Error.Code, message: resp.Error.Message}
	}
	var result InitializeResult
	_ = json.Unmarshal(resp.Result, &result)
	negotiated := result.ProtocolVersion
	if negotiated == "" {
		negotiated = version
	}
	if negotiated == wire.Version2026 || !slices.Contains(config.MCPProtocolVersions(), negotiated) {
		return AtStep(MethodInitialize, fmt.Errorf("%w: %q", errProtocolVersion, negotiated))
	}
	c.useEra(t, negotiated)
	if _, err := c.send(ctx, t, &Message{JSONRPC: "2.0", Method: MethodInitialized}, sendOptions{}); err != nil {
		slog.Warn("failed to send initialized notification", append([]any{"server", c.serverID}, upstreamLogAttrs(err)...)...)
	}
	return nil
}

// mirrorInput is what a 2026 tools/call's Mcp-Param-* headers are built
// from: the upstream tool's inputSchema and the parameters the client sent
// as Mcp-Param-* headers.
type mirrorInput struct {
	schema  json.RawMessage
	inbound http.Header
}

// exchange sends one request and returns its response. A legacy session the
// upstream ended (HTTP 404, answered at the session check, before any call
// runs) is re-initialized and the request retried once; a 2026 request
// refused with -32022 re-probes the era and is retried once.
func (c *Client) exchange(ctx context.Context, t Transport, method string, params json.RawMessage, opts sendOptions, mirror mirrorInput) (*Message, error) {
	for attempt := 0; ; attempt++ {
		msg, msgOpts, err := c.request(method, params, opts, mirror)
		if err != nil {
			return nil, err
		}
		sid := sessionOf(t)
		resp, err := c.send(ctx, t, msg, msgOpts)
		if attempt > 0 || err == nil {
			return resp, err
		}
		switch {
		case errors.Is(err, errSessionNotFound):
			slog.Info("mcp upstream session ended; re-initializing", "server", c.serverID, "method", method)
			if rerr := c.reinitialize(ctx, t, sid); rerr != nil {
				var limited *ratelimit.Error
				if errors.As(rerr, &limited) {
					return nil, fmt.Errorf("%w (re-initialize: %w)", err, rerr)
				}
				return nil, fmt.Errorf("%w (re-initialize: %v)", err, rerr)
			}
		case c.is2026() && unsupportedVersion(err):
			slog.Info("mcp upstream refused 2026-07-28; detecting its era again", "server", c.serverID)
			if rerr := c.reprobe(ctx, t); rerr != nil {
				var limited *ratelimit.Error
				if errors.As(rerr, &limited) {
					return nil, fmt.Errorf("%w (era probe: %w)", err, rerr)
				}
				return nil, fmt.Errorf("%w (era probe: %v)", err, rerr)
			}
		default:
			return nil, err
		}
	}
}

// request builds one request with a fresh id. On the 2026 era its params
// carry the per-request _meta, and opts the mirrored headers.
func (c *Client) request(method string, params json.RawMessage, opts sendOptions, mirror mirrorInput) (*Message, sendOptions, error) {
	if c.is2026() {
		info, _ := json.Marshal(gatewayClientInfo)
		var err error
		if params, err = wire.SetMeta(params, wire.RequestMeta(info)); err != nil {
			return nil, opts, fmt.Errorf("%s params: %w", method, err)
		}
		h := opts.header.Clone()
		if h == nil {
			h = http.Header{}
		}
		for k, vs := range wire.Mirrored(method, params, mirror.schema, mirror.inbound) {
			h[k] = vs
		}
		opts.header = h
	}
	return &Message{JSONRPC: "2.0", ID: c.newID(), Method: method, Params: params}, opts, nil
}

// sessionOf is t's legacy session id, or "".
func sessionOf(t Transport) string {
	if h, ok := t.(*HTTPTransport); ok {
		return h.session()
	}
	return ""
}

// unsupportedVersion reports a 2026-07-28 refusal of the protocol version.
func unsupportedVersion(err error) bool {
	var se *HTTPStatusError
	return errors.As(err, &se) && se.RPC != nil && se.RPC.Code == wire.CodeUnsupportedVersion
}

// send sends msg on t with opts (headers only where the transport has
// them). A request whose context ends before its answer is cancelled
// upstream with its own id (notifications/cancelled), except on the 2026 era,
// where closing the request is the cancellation. ctx's dispatch notice
// (WithDispatchNotice) runs once the request's bytes are written: HTTP
// requests are traced here, the stdio transport calls it after its write.
func (c *Client) send(ctx context.Context, t Transport, msg *Message, opts sendOptions) (*Message, error) {
	if c.life.Err() != nil {
		return nil, c.life.Err()
	}
	var resp *Message
	var err error
	opts.maxBytes = contentpolicy.ByteLimit(c.CallSettings().MaxResultBytes, opts.maxBytes)
	ctx = withWroteRequestNotice(ctx)
	if os, ok := t.(optionSender); ok {
		resp, err = os.sendWith(ctx, msg, opts)
	} else {
		if opts.auth != nil {
			return nil, errOptionUnsupported
		}
		resp, err = t.Send(ctx, msg)
	}
	if err != nil && msg.IsRequest() && ctx.Err() != nil && !c.is2026() {
		c.cancelUpstream(t, msg.ID, ctx.Err())
	}
	if err == nil && msg.IsRequest() && resp == nil {
		return nil, errUndecodable
	}
	if err == nil && resp != nil {
		c.recordActivity()
		answer.InTurn(ctx, len(resp.Result), func() { err = checkResponse(resp, opts.maxBytes) })
		if err != nil {
			return nil, err
		}
	}
	return resp, err
}

// checkResponse refuses a response whose result, or whole text, is over the content
// bounds.
func checkResponse(resp *Message, maxBytes int64) error {
	if len(resp.Result) > 0 {
		if _, err := contentpolicy.SelectResult(resp.Result, maxBytes); err != nil {
			return contentTransportError(err)
		}
	}
	raw, err := json.Marshal(resp)
	if err != nil {
		return contentpolicy.ErrShape
	}
	if err := contentpolicy.Envelope(raw, maxBytes); err != nil {
		return contentTransportError(err)
	}
	return nil
}

// cancelUpstream tells the upstream to stop the request id (best effort).
func (c *Client) cancelUpstream(t Transport, id json.RawMessage, cause error) {
	// A caller timeout may send cancellation, but an evicted connection may
	// not authenticate a new request, even a best-effort cancellation notice.
	if c.life.Err() != nil {
		return
	}
	params, _ := json.Marshal(map[string]any{"requestId": id, "reason": cause.Error()})
	ctx, cancel := context.WithTimeout(c.life, 2*time.Second)
	defer cancel()
	if _, err := t.Send(ctx, &Message{JSONRPC: "2.0", Method: MethodCancelled, Params: params}); err != nil {
		slog.Debug("mcp cancel notification not sent", append([]any{"server", c.serverID}, upstreamLogAttrs(err)...)...)
	}
}

// reinitialize starts a new legacy session after the upstream ended the one
// staleSID names; when another request already replaced it, it does nothing.
func (c *Client) reinitialize(ctx context.Context, t Transport, staleSID string) error {
	if _, ok := t.(*HTTPTransport); !ok {
		return errSessionNotFound
	}
	c.reinitMu.Lock()
	defer c.reinitMu.Unlock()
	if sessionOf(t) != staleSID {
		return nil
	}
	return c.initialize(ctx, t, c.Era())
}

// reprobe detects the era again, as a fresh connection would (the
// configured era, if any, is not re-tried: it is what was refused).
func (c *Client) reprobe(ctx context.Context, t Transport) error {
	c.reinitMu.Lock()
	defer c.reinitMu.Unlock()
	if !c.is2026() {
		return nil // another request already moved to the older era
	}
	ok, limited := c.probeDiscover(ctx, t)
	switch {
	case limited != nil:
		// The upstream is throttling, not refusing the era: answer its hint
		// rather than falling back to initialize and replaying the request.
		return limited
	case ok:
		return errors.New("server/discover still lists 2026-07-28")
	}
	return c.initialize(ctx, t, ProtocolVersion)
}

// errPingRefused is an answer to a ping that refuses the credential.
var errPingRefused = errors.New("mcp upstream: the ping was refused")

// ping checks the upstream is answering: ping, or server/discover on the
// 2026 era, which removed ping. A JSON-RPC or HTTP error answer still means
// the server is there; errPingRefused is one with 401 or 403.
func (c *Client) ping(ctx context.Context, t Transport) error {
	method := MethodPing
	if c.is2026() {
		method = MethodServerDiscover
	}
	_, err := c.exchange(ctx, t, method, nil, sendOptions{}, mirrorInput{})
	var se *HTTPStatusError
	var limited *ratelimit.Error
	if errors.As(err, &se) && (se.Status == http.StatusUnauthorized || se.Status == http.StatusForbidden) {
		return errPingRefused
	}
	if errors.As(err, &se) || errors.As(err, &limited) {
		return nil
	}
	return err
}

// Fault is why the client has no connection, or why its server gives no list of its
// tools; nil when neither is so.
func (c *Client) Fault() error {
	if err := c.fault.Load(); err != nil {
		return *err
	}
	return nil
}

// toolsListed keeps what a tools/list on ctx ended with. A server that does not
// know the method has no tools, one that asks to wait keeps the ones it named, and
// a listing that the gateway ended says nothing.
func (c *Client) toolsListed(ctx context.Context, err error) {
	var rpc *rpcFailureError
	var limited *ratelimit.Error
	switch {
	case err == nil, errors.As(err, &rpc) && rpc.code == ErrCodeMethodNotFound:
		c.fault.Store(nil)
	case errors.As(err, &limited), ctx.Err() != nil:
	default:
		c.fault.Store(&err)
	}
}

// relistTools lists the tools again; a failure keeps the list held before.
func (c *Client) relistTools(ctx context.Context, t Transport) {
	c.listMu.Lock()
	defer c.listMu.Unlock()
	if err := c.discoverTools(ctx, t); err != nil {
		slog.Warn("tool discovery failed", append([]any{"server", c.serverID}, upstreamLogAttrs(err)...)...)
	}
	c.listsRead()
}

// --- Lists ---------------------------------------------------------------------

// listAll stages every validated page and returns only a complete listing.
// Any malformed or overbudget page discards the entire staged refresh.
func (c *Client) listAll(ctx context.Context, t Transport, method, key string) ([]json.RawMessage, error) {
	limit := c.CallSettings().MaxResultBytes
	l, err := wire.AllBounded(ctx, func(ctx context.Context, cursor string) ([]json.RawMessage, string, error) {
		var params json.RawMessage
		if cursor != "" {
			params, _ = json.Marshal(map[string]string{"cursor": cursor})
		}
		resp, err := c.exchange(ctx, t, method, params, sendOptions{}, mirrorInput{})
		if err != nil {
			return nil, "", AtStep(method, err)
		}
		if resp.Error != nil {
			return nil, "", &rpcFailureError{method: method, code: resp.Error.Code, message: resp.Error.Message}
		}
		return decodeContentListPage(resp.Result, key)
	}, limit)
	return l.Items, err
}

// decodeList decodes raw items into T (whose decoder keeps Raw).
func decodeList[T any](items []json.RawMessage) ([]T, error) {
	out := make([]T, 0, len(items))
	for _, raw := range items {
		var v T
		if err := json.Unmarshal(raw, &v); err != nil {
			return nil, err
		}
		out = append(out, v)
	}
	return out, nil
}

// refreshLists lists tools, resources and prompts again; a failure keeps the
// list held before.
func (c *Client) refreshLists(ctx context.Context, t Transport) {
	c.listMu.Lock()
	defer c.listMu.Unlock()
	if err := c.discoverTools(ctx, t); err != nil {
		slog.Warn("tool discovery failed", append([]any{"server", c.serverID}, upstreamLogAttrs(err)...)...)
	}
	if err := c.discoverResources(ctx, t); err != nil {
		slog.Debug("resource discovery failed (may not be supported)", append([]any{"server", c.serverID}, upstreamLogAttrs(err)...)...)
	}
	if err := c.discoverPrompts(ctx, t); err != nil {
		slog.Debug("prompt discovery failed (may not be supported)", append([]any{"server", c.serverID}, upstreamLogAttrs(err)...)...)
	}
	c.listsRead()
}

// discoverTools lists every tool page and caches the list; a list that
// differs from the one held emits the change event.
func (c *Client) discoverTools(ctx context.Context, t Transport) (err error) {
	defer func() { c.toolsListed(ctx, err) }()
	raw, err := c.listAll(ctx, t, MethodToolsList, "tools")
	if err != nil {
		return err
	}
	tools, err := decodeList[Tool](raw)
	if err != nil {
		return fmt.Errorf("decode tools/list: %w", err)
	}
	old := c.tools.Swap(&tools)
	if old != nil && sameRaw(*old, tools, func(t Tool) []byte { return t.Raw }) {
		return nil
	}
	if fn := c.onToolsChanged.Load(); fn != nil {
		(*fn)(c.serverID, CloneToolList(tools))
	}
	return nil
}

// sameRaw reports whether two lists hold the same items, byte for byte.
func sameRaw[T any](a, b []T, raw func(T) []byte) bool {
	return slices.EqualFunc(a, b, func(x, y T) bool { return string(raw(x)) == string(raw(y)) })
}

// discoverResources lists every resource page and caches the list.
func (c *Client) discoverResources(ctx context.Context, t Transport) error {
	raw, err := c.listAll(ctx, t, MethodResourcesList, "resources")
	if err != nil {
		return err
	}
	resources, err := decodeList[Resource](raw)
	if err != nil {
		return fmt.Errorf("decode resources/list: %w", err)
	}
	c.resources.Store(&resources)
	return nil
}

// discoverPrompts lists every prompt page and caches the list.
func (c *Client) discoverPrompts(ctx context.Context, t Transport) error {
	raw, err := c.listAll(ctx, t, MethodPromptsList, "prompts")
	if err != nil {
		return err
	}
	prompts, err := decodeList[Prompt](raw)
	if err != nil {
		return fmt.Errorf("decode prompts/list: %w", err)
	}
	c.prompts.Store(&prompts)
	return nil
}

// requestRefresh asks for one list refresh; requests coalesce.
func (c *Client) requestRefresh() {
	select {
	case c.refresh <- struct{}{}:
	default:
	}
}

// refreshLoop refreshes the lists every ToolsCacheTTL and on request (an
// upstream list_changed), until t's monitors end.
func (c *Client) refreshLoop(ctx context.Context, t Transport) {
	ttl := time.NewTicker(time.Duration(c.toolsCacheTTL.Load()))
	defer ttl.Stop()
	serialized := c.cfg.TransportType == "stdio" || c.cfg.TransportType == "sse"
	for {
		periodic := false
		select {
		case <-ctx.Done():
			return
		case <-c.newTTL:
			ttl.Reset(time.Duration(c.toolsCacheTTL.Load()))
			continue
		case <-ttl.C:
			periodic = true
		case <-c.refresh:
		}
		if periodic && serialized && c.inFlight.Load() > 0 {
			continue
		}
		rctx, cancel := context.WithTimeout(ctx, 30*time.Second)
		c.refreshLists(rctx, t)
		cancel()
	}
}

// SetOnListsRead sets a callback for each time that the lists were read again, whether
// they changed or not: after the interval, on request, with a new connection, and when a
// fault is over. A pool takes them over then, and needs no clock of its own. It is called
// while no other reading goes on, so it only takes note.
func (c *Client) SetOnListsRead(fn func()) { c.onListsRead.Store(&fn) }

// SetToolsCacheTTL makes d the time between two readings of the lists, from now on. 0 is
// the default.
func (c *Client) SetToolsCacheTTL(d time.Duration) {
	if d <= 0 {
		d = defaultToolsCacheTTL
	}
	if c.toolsCacheTTL.Swap(int64(d)) == int64(d) {
		return
	}
	select {
	case c.newTTL <- struct{}{}:
	default: // the loop has not read the one before yet, and reads this one with it
	}
}

// listen stream backoff bounds.
const (
	listenBaseBackoff = time.Second
	listenMaxBackoff  = 30 * time.Second
)

// listenLoop keeps the upstream's notification stream open on an HTTP
// transport: a legacy session's GET stream, or 2026's subscriptions/listen.
// Its messages go to handleMessage. A stream that ends is reopened with
// backoff, and the lists are refreshed then, for anything missed; an upstream
// without such a stream leaves the TTL refresh alone.
func (c *Client) listenLoop(ctx context.Context, t Transport) {
	h, ok := t.(*HTTPTransport)
	if !ok {
		return
	}
	backoff := listenBaseBackoff
	for ctx.Err() == nil {
		sid := h.session()
		var listen *Message
		var header http.Header
		switch {
		case c.is2026():
			params, _ := json.Marshal(map[string]any{"notifications": []string{
				MethodToolsListChanged, methodResourcesListChanged, methodPromptsListChanged}})
			msg, opts, err := c.request(MethodSubscriptionsListen, params, sendOptions{}, mirrorInput{})
			if err != nil {
				return
			}
			listen, header = msg, opts.header
		case sid == "":
			return // a legacy server without a session has no GET stream
		}
		opened := time.Now()
		err := h.stream(ctx, listen, header, c.handleMessage)
		var limited *ratelimit.Error
		switch {
		case ctx.Err() != nil:
			return
		case errors.As(err, &limited):
			// HTTP throttling stopped this listener before it became a typed
			// error. Keep that behavior; do not add automatic retry traffic.
			slog.Debug("mcp upstream notification stream is rate limited; refreshing on the TTL", "server", c.serverID)
			return
		case errors.Is(err, errStreamUnsupported):
			slog.Debug("mcp upstream has no notification stream; refreshing on the TTL", "server", c.serverID, "error", err)
			return
		case errors.Is(err, errSessionNotFound):
			if rerr := c.reinitialize(ctx, t, sid); rerr != nil {
				slog.Warn("mcp re-initialize for the notification stream failed", append([]any{"server", c.serverID}, upstreamLogAttrs(rerr)...)...)
			}
		}
		if time.Since(opened) > listenMaxBackoff {
			backoff = listenBaseBackoff
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(backoff):
		}
		backoff = min(2*backoff, listenMaxBackoff)
		c.requestRefresh()
	}
}

// handleMessage takes the upstream's messages that answer no request: a list
// change refreshes the lists, progress goes to the call whose token it
// carries (anything else is dropped), and a server request is answered.
func (c *Client) handleMessage(m *Message) {
	if m == nil {
		return
	}
	c.recordActivity()
	switch {
	case m.Method == MethodToolsListChanged || m.Method == methodResourcesListChanged || m.Method == methodPromptsListChanged:
		c.requestRefresh()
	case m.Method == MethodProgress:
		if sink, params, ok := c.tokens.Route(m.Params); ok {
			sink(params)
		}
	case m.IsRequest():
		c.answerServerRequest(m)
	}
}

// maxServerAnswers is how many answers to one server's own requests are sent
// at a time. Each holds a goroutine and a POST until the server takes it.
const maxServerAnswers = 8

// answerServerRequest answers a legacy server's own request: ping, and a
// refusal for everything else (elicitation and sampling belong to the translation step), so the
// server never waits on the gateway. A server that sends requests faster than
// it takes the answers gets no answer to those past maxServerAnswers.
func (c *Client) answerServerRequest(m *Message) {
	t := c.currentTransport()
	if t == nil {
		return
	}
	if c.answers.Add(1) > maxServerAnswers {
		c.answers.Add(-1)
		slog.Debug("mcp server request dropped: too many answers are waiting on the server", "server", c.serverID, "method", m.Method)
		return
	}
	resp := NewErrorResponse(m.ID, ErrCodeMethodNotFound, "the gateway does not serve "+m.Method)
	if m.Method == MethodPing {
		resp, _ = NewResponse(m.ID, struct{}{})
	}
	go func() {
		defer c.answers.Add(-1)
		ctx, cancel := context.WithTimeout(c.life, 10*time.Second)
		defer cancel()
		if _, err := t.Send(ctx, resp); err != nil {
			slog.Debug("mcp answer to a server request not sent", append([]any{"server", c.serverID, "method", m.Method}, upstreamLogAttrs(err)...)...)
		}
	}()
}

// --- Raw calls: the factory's UpstreamClient and the upstream hook ---------------

// UpstreamError is a JSON-RPC error an upstream answered a call with; Code
// is the upstream's own, kept for the in-band upstream_error.
type UpstreamError struct {
	Code    int
	Message string
	Data    json.RawMessage
}

func (e *UpstreamError) Error() string {
	return fmt.Sprintf("upstream JSON-RPC error %d: %s", e.Code, e.Message)
}

// ErrResultTooLarge is an upstream answer over mcp.max_result_bytes.
var ErrResultTooLarge = wire.ErrTooLarge

type notificationSinkKey struct{}

// WithUpstreamNotifications returns ctx carrying fn: the upstream's
// notifications for a call made with ctx (its progress, with the caller's own
// progressToken restored) go to fn, from the goroutine reading the upstream,
// until the call returns. Without it they are dropped.
func WithUpstreamNotifications(ctx context.Context, fn func(*Message)) context.Context {
	return context.WithValue(ctx, notificationSinkKey{}, fn)
}

// CallToolRaw calls one upstream tool and returns its result as the
// upstream sent it. opts.ForwardHeaders carries the client's headers: only
// the server's forward_headers are forwarded, and an Mcp-Param-{Name} entry
// names a parameter the client sent, regenerated from the arguments.
func (c *Client) CallToolRaw(ctx context.Context, name string, args json.RawMessage, opts CallOptions) (json.RawMessage, error) {
	params := map[string]json.RawMessage{"name": mustJSON(name)}
	if len(args) > 0 && string(args) != "null" {
		params["arguments"] = args
	}
	return c.callRaw(ctx, MethodToolsCall, params, c.toolSchema(name), opts)
}

// ReadResourceRaw reads one upstream resource, raw.
func (c *Client) ReadResourceRaw(ctx context.Context, uri string, opts CallOptions) (json.RawMessage, error) {
	return c.callRaw(ctx, MethodResourcesRead, map[string]json.RawMessage{"uri": mustJSON(uri)}, nil, opts)
}

// GetPromptRaw gets one upstream prompt, raw.
func (c *Client) GetPromptRaw(ctx context.Context, name string, args json.RawMessage, opts CallOptions) (json.RawMessage, error) {
	params := map[string]json.RawMessage{"name": mustJSON(name)}
	if len(args) > 0 && string(args) != "null" {
		params["arguments"] = args
	}
	return c.callRaw(ctx, MethodPromptsGet, params, nil, opts)
}

func mustJSON(v any) json.RawMessage {
	b, _ := json.Marshal(v)
	return b
}

// callRaw sends one call: bounded by the server's timeout (else
// opts.Timeout, the caller's tool_call_timeout) and the caller's deadline;
// with a gateway progress token in place of the caller's; with opts.Meta in
// _meta; with the per-call credential, the forwarded headers and the answer
// bound.
func (c *Client) callRaw(ctx context.Context, method string, params map[string]json.RawMessage, schema json.RawMessage, opts CallOptions) (json.RawMessage, error) {
	t, err := c.readyTransport()
	if err != nil {
		return nil, err
	}
	settings := c.CallSettings()
	callTok := c.enterCall(c.callSilenceLimit(ctx, settings, opts))
	defer c.leaveCall(callTok)
	activityBefore := c.activitySeq.Load()
	caller, stop, start, full := ctx, func() {}, c.clockNow(), ""
	var pt *progressTracker
	timeout := firstSet(settings.Timeout, opts.Timeout)
	if timeout > 0 {
		extender := deadlineExtenderOf(ctx)
		hasProgress := opts.ProgressToken != ""
		needsSlot := opts.GoOn != nil && (settings.Timeout <= 0 || settings.TimeoutDefault)
		if hasProgress {
			pt = newProgressTracker(start, timeout, opts.MaxTimeout, extender, needsSlot, c.clockNow)
		}
		var goOn func() time.Duration
		if needsSlot {
			leave := func() {}
			defer func() { leave() }()
			goOn = func() (more time.Duration) {
				var left func()
				if more, left, full = opts.GoOn(); left != nil {
					leave = left
				}
				if more <= 0 {
					return 0
				}
				if pt != nil {
					more = pt.onSlotGranted(more)
					if more <= 0 {
						return 0
					}
				}
				newLimit := max(timeout+more, c.clockNow().Sub(start)+more)
				if opts.Longest > 0 && !hasProgress {
					wholeLimit := max(opts.Longest, timeout)
					if newLimit > wholeLimit {
						newLimit = wholeLimit
					}
				}
				c.extendCallSilence(callTok, newLimit)
				if extender != nil {
					extender(c.clockNow().Add(more))
				}
				return more
			}
		}
		if opts.Longest > 0 {
			wholeLimit := max(opts.Longest, timeout)
			if hasProgress {
				maxPossible := maxProgressDeadline(timeout, opts.MaxTimeout)
				if needsSlot && opts.MaxTimeout == 0 && maxPossible < DefaultMaxProgressCeiling {
					maxPossible = DefaultMaxProgressCeiling
				}
				wholeLimit = max(wholeLimit, maxPossible)
			}
			whole, cancel := context.WithTimeout(ctx, wholeLimit)
			defer cancel()
			ctx = whole
		}
		limited, cancel := models.WithStreamLimitGoOn(ctx, timeout, goOn) // rests while the answer waits for memory
		if pt != nil {
			pt.attach(limited)
			stop = func() {
				cancel()
				pt.stop()
			}
			defer stop()
			ctx = pt
		} else {
			defer cancel()
			ctx, stop = limited, cancel
		}
	}
	meta := make(map[string]json.RawMessage, len(opts.Meta)+1)
	for k, v := range opts.Meta {
		meta[k] = v
	}
	releaseToken := func() {}
	if opts.ProgressToken != "" {
		sink, _ := ctx.Value(notificationSinkKey{}).(func(*Message))
		token, release := c.tokens.Issue(progressTokenJSON(opts.ProgressToken), func(p json.RawMessage) {
			if pt != nil && ctx.Err() == nil {
				pt.Extend(p)
			}
			if sink != nil {
				sink(&Message{JSONRPC: "2.0", Method: MethodProgress, Params: p})
			}
		})
		releaseToken = release
		defer func() { releaseToken() }()
		meta[wire.MetaProgressToken] = token
	}
	body, err := json.Marshal(params)
	if err != nil {
		return nil, err
	}
	if body, err = wire.SetMeta(body, meta); err != nil {
		return nil, err
	}
	so := sendOptions{auth: opts.Auth, header: wire.Forwarded(opts.ForwardHeaders, settings.ForwardHeaders), maxBytes: settings.MaxResultBytes}
	resp, err := c.exchange(ctx, t, method, body, so, mirrorInput{schema: schema, inbound: opts.ForwardHeaders})
	timeIsUp := ctx.Err() == context.DeadlineExceeded && caller.Err() == nil
	releaseToken()
	releaseToken = func() {}
	stop() // goOn has set full, or does not run any more
	if err != nil {
		c.recordCallTimeout(t, activityBefore, timeout, err)
		// A throttle met while recovering (re-initialize, era probe) wraps
		// the refusal that started the recovery; the throttle is the answer.
		var limited *ratelimit.Error
		if errors.As(err, &limited) {
			return nil, limited
		}
		var se *HTTPStatusError
		if errors.As(err, &se) && se.RPC != nil {
			return nil, &UpstreamError{Code: se.RPC.Code, Message: se.RPC.Message, Data: se.RPC.Data}
		}
		if timeIsUp && errors.Is(err, context.DeadlineExceeded) && !answer.HasWaited(err) {
			return nil, &callTimeout{after: c.clockNow().Sub(start), full: full, err: err}
		}
		return nil, err
	}
	if resp.Error != nil {
		return nil, &UpstreamError{Code: resp.Error.Code, Message: resp.Error.Message, Data: resp.Error.Data}
	}
	if int64(len(resp.Result)) > settings.MaxResultBytes {
		return nil, fmt.Errorf("%w: %d bytes", ErrResultTooLarge, len(resp.Result))
	}
	return resp.Result, nil
}

// firstSet is the first of a and b that is set.
func firstSet(a, b time.Duration) time.Duration {
	if a > 0 {
		return a
	}
	return b
}

// progressTokenJSON is a caller's progressToken as JSON: CallOptions carries
// its JSON text (a number, or a quoted string); bare text is a string.
func progressTokenJSON(s string) json.RawMessage {
	var v any
	if json.Unmarshal([]byte(s), &v) == nil {
		switch v.(type) {
		case string, float64:
			return json.RawMessage(s)
		}
	}
	return mustJSON(s)
}

// LogSecrets returns the credentials configured on this MCP client for log redaction.
func (c *Client) LogSecrets() []string {
	if c == nil {
		return nil
	}
	return c.cfg.Auth.Secrets()
}
