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

// MCPElicitationTranslator implements mcp.Translator for MCP 2025 interactive
// elicitation (elicitation/create). When the connected client advertises
// capabilities.elicitation and holds an open Streamable HTTP SSE stream, it
// forwards elicitation/create requests to the client and returns the client's
// decision. Otherwise it cleanly returns {"action":"decline"} so callers fall
// back to the existing async approval workflow.
type MCPElicitationTranslator struct {
	srvPtr  atomic.Pointer[mcpServerHolder]
	timeout time.Duration
}

var _ mcp.Translator = (*MCPElicitationTranslator)(nil)

// initMCPTranslate is the MCP wiring step "translate" (mcpWiringOrder).
func initMCPTranslate(d *wiringDeps, deps *mcp.Deps) error {
	if d.cfg == nil || !d.cfg.MCP.Enabled {
		return nil
	}
	tr := newMCPElicitationTranslator(defaultElicitationTimeout)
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

func newMCPElicitationTranslator(timeout time.Duration) *MCPElicitationTranslator {
	if timeout <= 0 {
		timeout = defaultElicitationTimeout
	}
	return &MCPElicitationTranslator{timeout: timeout}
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
// For "elicitation/create" on an elicitation-capable session with an open SSE
// stream, it relays the prompt to the client and waits for the response.
// Unsupported methods return an error; unavailable elicitation returns
// {"action":"decline"} so async approval fallback remains intact.
func (t *MCPElicitationTranslator) ServerRequest(cc *mcp.CallContext, method string, params json.RawMessage) (json.RawMessage, error) {
	if method != "elicitation/create" {
		return nil, errors.New("mcp: server-initiated request " + method + " is not supported")
	}
	if cc == nil || !cc.ClientSupportsElicitation() {
		return declineElicitationJSON, nil
	}
	srv := t.server()
	sess := cc.Session()
	if srv == nil || sess == nil || !srv.HasOpenSessionStream(sess) {
		return declineElicitationJSON, nil
	}

	trimmedParams := bytes.TrimSpace(params)
	if len(trimmedParams) == 0 || !json.Valid(trimmedParams) {
		return declineElicitationJSON, nil
	}

	reqID, err := json.Marshal("elicit-" + ulid.Make().String())
	if err != nil {
		return declineElicitationJSON, nil
	}
	msg := mcp.Message{
		JSONRPC: "2.0",
		ID:      reqID,
		Method:  "elicitation/create",
		Params:  trimmedParams,
	}
	payload, err := json.Marshal(msg)
	if err != nil {
		return declineElicitationJSON, nil
	}

	ctx, cancel := context.WithTimeout(cc.Context(), t.timeout)
	defer cancel()

	resp, err := srv.SendSessionRequest(ctx, sess, reqID, payload)
	if err != nil {
		slog.Info("mcp elicitation fell back to decline",
			"tool", cc.Tool.ExposedName,
			"org_id", cc.Principal.OrgID,
			"reason", err.Error(),
		)
		return declineElicitationJSON, nil
	}
	if resp == nil || resp.Error != nil || len(bytes.TrimSpace(resp.Result)) == 0 {
		return declineElicitationJSON, nil
	}

	var check struct {
		Action string `json:"action"`
	}
	if json.Unmarshal(resp.Result, &check) != nil {
		return declineElicitationJSON, nil
	}
	switch strings.ToLower(strings.TrimSpace(check.Action)) {
	case "accept", "decline", "cancel":
		return append(json.RawMessage(nil), bytes.TrimSpace(resp.Result)...), nil
	default:
		return declineElicitationJSON, nil
	}
}
