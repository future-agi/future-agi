package mcp

import (
	"context"
	"encoding/json"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// upstreamFailureDetail is all a caller is told when an upstream MCP server
// fails; the upstream's own text is only logged, after redaction.
const upstreamFailureDetail = "upstream server error"

// ToolCallGuard validates MCP tool calls before and after execution.
type ToolCallGuard interface {
	// CheckPre validates a tool call before forwarding to upstream.
	// Returns an error message if blocked, or "" if allowed.
	CheckPre(toolName, serverID string, arguments map[string]interface{}) string

	// CheckPost validates a tool call result after receiving from upstream.
	// Returns an error message if the result should be blocked, or "" if allowed.
	CheckPost(toolName, serverID string, result *ToolCallResult) string
}

// KeyAuthenticator looks up an API key from a raw bearer token. valid is
// false for an unknown or inactive key.
type KeyAuthenticator interface {
	AuthenticateKey(rawKey string) (grant KeyGrant, valid bool)
}

// KeyAuthenticatorContext is an optional KeyAuthenticator extension. err wraps
// auth.ErrAuthStoreUnavailable when the key's state could not be read; the
// caller then answers 503 with Retry-After, not 401.
type KeyAuthenticatorContext interface {
	AuthenticateKeyContext(ctx context.Context, rawKey string) (grant KeyGrant, valid bool, err error)
}

// KeyGrant is what per-key auth knows about a valid key: who it is, which owns
// the sessions it opens, and which tools it may use.
type KeyGrant struct {
	KeyID        string
	OrgID        string // "" for a key with no org
	AllowedTools []string
	DeniedTools  []string
}

// contextKey is an unexported type for context keys in this package.
type contextKey int

const (
	ctxKeyAllowedTools contextKey = iota
	ctxKeyDeniedTools
	ctxKeySessionOwner
)

// Server is the MCP server handler for Agentcc.
// It serves as a gateway: agents connect to Agentcc via MCP, and Agentcc
// aggregates tools from all upstream MCP servers.
type Server struct {
	virtualServersEnabled bool
	registry              *Registry
	sessions              *SessionManager
	clients               map[string]*Client // server ID → client
	clientsMu             sync.RWMutex
	depth                 *DepthTracker
	toolTimeout           time.Duration
	long                  *longCalls // nil: no call goes on after toolTimeout
	longestCall           time.Duration
	serverInfo            Implementation
	sseClients            map[string]chan []byte // session ID → SSE channel
	sseMu                 sync.RWMutex
	legacySSE             map[string]*legacySSESession
	legacySSEByKey        map[string]int
	legacySSEByOrg        map[string]int
	streamsByKey          map[string]int // open GET streams of sessions (admitStream)
	streamsByOrg          map[string]int
	guard                 ToolCallGuard    // optional static pre/post tool call guardrail
	orgGuardFactory       OrgGuardFactory  // optional per-org input/output guardrail builder
	orgRateCounters       sync.Map         // "<org>\x00<tool>" → *orgToolRateCounter
	separator             string           // legacy tool name separator (default "_")
	keyAuth               KeyAuthenticator // optional per-key tool filtering

	// depsPtr holds the chain's late-bound dependencies (SetDeps, Deps).
	depsPtr atomic.Pointer[Deps]
	search  atomic.Pointer[hybridSearch] // explicit per-org hybrid opt-in
	// probeCatalog is the connector catalog a probe's catalog_ref reads
	// (SetProbeCatalog).
	probeCatalog atomic.Pointer[credtemplate.Catalog]
	// hookObserver sees every chain hook as it runs: a test seam, nil in a
	// running gateway (observeHook).
	hookObserver func(hook string, cc *CallContext)

	admissionLifecycle admissionLifecycle
}

// ServerConfig holds configuration for the MCP server.
type ServerConfig struct {
	// Named selections only; never disable shared tenant isolation. Restart to change.
	VirtualServersEnabled bool
	MaxAgentDepth         int
	ToolCallTimeout       time.Duration // 0: nobody set it (longCalls)
	LongCalls             int           // calls that may take longer than defaultToolTimeout at once
	LongCallsOfOrg        int           // and those of one organization
	MaxRequestTimeout     time.Duration // the longest a call may last (CallOptions.Longest)
	SessionTTL            time.Duration
	Separator             string
	RedisClient           *redisstate.Client
	RedisPrefix           string
}

// SetGuard attaches a tool call guardrail to the MCP server.
func (s *Server) SetGuard(guard ToolCallGuard) {
	s.guard = guard
}

// SetOrgGuardFactory attaches a builder for per-organization MCP guardrails
// (validate_inputs / validate_outputs) evaluated alongside org allowed_servers,
// blocked_tools, and tool_rate_limits.
func (s *Server) SetOrgGuardFactory(fn OrgGuardFactory) {
	s.orgGuardFactory = fn
}

// SetKeyAuth attaches a per-key tool authenticator to the MCP server.
func (s *Server) SetKeyAuth(auth KeyAuthenticator) {
	s.keyAuth = auth
}

// NewServer creates a new MCP server handler.
func NewServer(cfg ServerConfig) *Server {
	var long *longCalls
	if cfg.ToolCallTimeout <= 0 {
		cfg.ToolCallTimeout = defaultToolTimeout
		if cfg.LongCallsOfOrg > 0 {
			long = newLongCalls(cfg.LongCalls, cfg.LongCallsOfOrg)
		}
	}
	if cfg.Separator == "" {
		cfg.Separator = "_"
	}

	var sessions *SessionManager
	if cfg.RedisClient != nil || cfg.RedisPrefix != "" {
		sessions = NewRedisSessionManager(cfg.RedisClient, cfg.RedisPrefix, cfg.SessionTTL)
	} else {
		sessions = NewSessionManager(cfg.SessionTTL)
	}

	return &Server{
		virtualServersEnabled: cfg.VirtualServersEnabled,
		registry:              NewRegistry(cfg.Separator),
		separator:             cfg.Separator,
		sessions:              sessions,
		clients:               make(map[string]*Client),
		depth:                 NewDepthTracker(cfg.MaxAgentDepth),
		toolTimeout:           cfg.ToolCallTimeout,
		long:                  long,
		longestCall:           cfg.MaxRequestTimeout,
		serverInfo: Implementation{
			Name:    "agentcc-gateway",
			Version: "1.0.0",
		},
		sseClients:     make(map[string]chan []byte),
		legacySSE:      make(map[string]*legacySSESession),
		legacySSEByKey: make(map[string]int),
		legacySSEByOrg: make(map[string]int),
	}
}

// RegisterClient adds an upstream MCP client and registers its tools, resources, and prompts.
func (s *Server) RegisterClient(client *Client) {
	s.clientsMu.Lock()
	s.clients[client.ServerID()] = client
	s.clientsMu.Unlock()

	// Register tools in the aggregated catalog.
	tools := client.Tools()
	s.registry.RegisterServer(client.ServerID(), tools)

	// Register resources and prompts.
	if resources := client.Resources(); len(resources) > 0 {
		s.registry.RegisterResources(client.ServerID(), resources)
	}
	if prompts := client.Prompts(); len(prompts) > 0 {
		s.registry.RegisterPrompts(client.ServerID(), prompts)
	}

	// Listen for tool list changes.
	client.SetOnToolsChanged(func(serverID string, tools []Tool) {
		s.registry.RegisterServer(serverID, tools)
		s.notifyToolsChanged()
	})
}

// UnregisterClient removes an upstream MCP client and its tools.
func (s *Server) UnregisterClient(serverID string) {
	s.clientsMu.Lock()
	client, ok := s.clients[serverID]
	if ok {
		delete(s.clients, serverID)
	}
	s.clientsMu.Unlock()

	s.registry.UnregisterServer(serverID)

	if client != nil {
		client.Close()
	}
	s.notifyToolsChanged()
}

// Registry returns the tool registry.
func (s *Server) Registry() *Registry {
	return s.registry
}

// Close shuts down the server and all upstream connections.
// Shutdown is Close bounded by ctx, for the gateway's shutdown: it returns when clients and hosted session cleanup
// have completed, or with ctx.Err() when ctx ends first, leaving the rest in the
// background.
func (s *Server) Shutdown(ctx context.Context) error {
	done := s.beginClose()
	select {
	case <-done:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

// Close closes every session, upstream client and stream. It waits for each
// client's Close and for hosted session lease/local capacity cleanup.
func (s *Server) Close() {
	<-s.beginClose()
}

func (s *Server) closeResources() {
	s.sessions.Close()

	// Take the clients out under the lock, then close them in parallel with
	// it released: a stdio client's Close can take its whole shutdown ladder
	// (stdin close, grace, SIGTERM, wait, SIGKILL), and one after another
	// they would hold clientsMu for the sum.
	s.clientsMu.Lock()
	clients := make([]*Client, 0, len(s.clients))
	for _, client := range s.clients {
		clients = append(clients, client)
	}
	s.clients = make(map[string]*Client)
	s.clientsMu.Unlock()
	var wg sync.WaitGroup
	for _, client := range clients {
		wg.Add(1)
		go func(c *Client) {
			defer wg.Done()
			c.Close()
		}(client)
	}
	wg.Wait()

	s.sseMu.Lock()
	for id, ch := range s.sseClients {
		close(ch)
		delete(s.sseClients, id)
	}
	for id, sess := range s.legacySSE {
		s.removeLegacySSESessionLocked(id, sess)
	}
	s.sseMu.Unlock()
}

// notifyToolsChanged sends a tools/list_changed notification to all connected SSE clients.
func (s *Server) notifyToolsChanged() {
	notif, err := NewNotification(MethodToolsListChanged, nil)
	if err != nil {
		return
	}
	data, err := json.Marshal(notif)
	if err != nil {
		return
	}

	s.sseMu.RLock()
	defer s.sseMu.RUnlock()

	for _, ch := range s.sseClients {
		select {
		case ch <- data:
		default:
			// Channel full, skip this client.
		}
	}
}
