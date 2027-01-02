package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"strings"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/oklog/ulid/v2"
)

const defaultElicitationTimeout = 60 * time.Second

type mcpServerHolder struct {
	srv *mcp.Server
}

// MCPElicitationTranslator implements mcp.Translator (and
// mcp.InteractiveApprovalTranslator) for MCP 2025 interactive elicitation.
//
// Interactive tool-approval elicitation is OFF by default
// (interactiveApprovals == false) so clients cannot self-approve held tool
// calls and all approvals route through ApprovalManager. Only when explicitly
// opted in (mcp.interactive_elicitation: true) will held tool approvals be
// translated to elicitation/create over the session's active SSE stream.
type MCPElicitationTranslator struct {
	srvPtr               atomic.Pointer[mcpServerHolder]
	timeout              time.Duration
	interactiveApprovals bool
}

var (
	_ mcp.Translator                    = (*MCPElicitationTranslator)(nil)
	_ mcp.InteractiveApprovalTranslator = (*MCPElicitationTranslator)(nil)
)

// initMCPTranslate is the MCP wiring step "translate" (mcpWiringOrder).
func initMCPTranslate(d *wiringDeps, deps *mcp.Deps) error {
	if d.cfg == nil || !d.cfg.MCP.Enabled {
		return nil
	}
	tr := newMCPElicitationTranslator(defaultElicitationTimeout, d.cfg.MCP.InteractiveElicitation)
	deps.Translator = tr
	d.afterServer(func() error {
		if d.server != nil {
			if srv := d.server.MCP(); srv != nil {
				tr.SetServer(srv)
			}
		}
		return nil
	})
	return nil
}

func newMCPElicitationTranslator(timeout time.Duration, interactiveApprovals bool) *MCPElicitationTranslator {
	if timeout <= 0 {
		timeout = defaultElicitationTimeout
	}
	return &MCPElicitationTranslator{
		timeout:              timeout,
		interactiveApprovals: interactiveApprovals,
	}
}

// AllowsInteractiveApproval reports whether interactive MCP 2025 elicitation
// is explicitly enabled for tool approvals.
func (t *MCPElicitationTranslator) AllowsInteractiveApproval() bool {
	return t != nil && t.interactiveApprovals
}

// SetServer binds the MCP server whose active SSE sessions carry interactive
// elicitation requests and responses.
func (t *MCPElicitationTranslator) SetServer(srv *mcp.Server) {
	if srv == nil {
		return
	}
	t.srvPtr.Store(&mcpServerHolder{srv: srv})
}

func (t *MCPElicitationTranslator) server() *mcp.Server {
	if h := t.srvPtr.Load(); h != nil {
		return h.srv
	}
	return nil
}

var declineElicitationJSON = json.RawMessage(`{"action":"decline"}`)

// ServerRequest handles server-initiated JSON-RPC requests during a tool call.
// Unsupported methods return an error; unavailable elicitation returns
// {"action":"decline"}.
func (t *MCPElicitationTranslator) ServerRequest(cc *mcp.CallContext, method string, params json.RawMessage) (json.RawMessage, error) {
	if method != "elicitation/create" {
		return nil, errors.New("mcp: server-initiated request " + method + " is not supported")
	}
	raw, delivered, err := t.elicitOverSession(cc, params)
	if err != nil || !delivered {
		return declineElicitationJSON, nil
	}
	return raw, nil
}

// ElicitApproval delivers an interactive elicitation/create request for an
// explicitly opted-in tool approval. Returns (resp, true, nil) ONLY when the
// client actually responded on the bound session, and (nil, false, nil) when
// interactive delivery is unavailable (opt-in disabled, no open SSE stream,
// session closed, or timeout) so ApprovalManager fallback applies cleanly.
func (t *MCPElicitationTranslator) ElicitApproval(cc *mcp.CallContext, params json.RawMessage) (json.RawMessage, bool, error) {
	if !t.AllowsInteractiveApproval() {
		return nil, false, nil
	}
	return t.elicitOverSession(cc, params)
}

func (t *MCPElicitationTranslator) elicitOverSession(cc *mcp.CallContext, params json.RawMessage) (json.RawMessage, bool, error) {
	if cc == nil || !cc.ClientSupportsElicitation() {
		return nil, false, nil
	}
	srv := t.server()
	sess := cc.Session()
	if srv == nil || sess == nil || !srv.HasOpenSessionStream(sess) {
		return nil, false, nil
	}

	trimmedParams := bytes.TrimSpace(params)
	if len(trimmedParams) == 0 || !json.Valid(trimmedParams) {
		return nil, false, nil
	}

	reqID, err := json.Marshal("elicit-" + ulid.Make().String())
	if err != nil {
		return nil, false, nil
	}
	msg := mcp.Message{
		JSONRPC: "2.0",
		ID:      reqID,
		Method:  "elicitation/create",
		Params:  trimmedParams,
	}
	payload, err := json.Marshal(msg)
	if err != nil {
		return nil, false, nil
	}

	ctx, cancel := context.WithTimeout(cc.Context(), t.timeout)
	defer cancel()

	resp, err := srv.SendSessionRequest(ctx, sess, reqID, payload)
	if err != nil {
		slog.Info("mcp elicitation unavailable; falling back",
			"tool", cc.Tool.ExposedName,
			"org_id", cc.Principal.OrgID,
			"reason", err.Error(),
		)
		return nil, false, nil
	}
	if resp == nil || resp.Error != nil || len(bytes.TrimSpace(resp.Result)) == 0 {
		return nil, false, nil
	}

	var check struct {
		Action string `json:"action"`
	}
	if json.Unmarshal(resp.Result, &check) != nil {
		return append(json.RawMessage(nil), bytes.TrimSpace(resp.Result)...), true, nil
	}
	switch strings.ToLower(strings.TrimSpace(check.Action)) {
	case "accept", "decline", "cancel":
		return append(json.RawMessage(nil), bytes.TrimSpace(resp.Result)...), true, nil
	default:
		return append(json.RawMessage(nil), bytes.TrimSpace(resp.Result)...), true, nil
	}
}
