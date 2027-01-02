package mcp

import (
	"encoding/json"
	"errors"
	"net/http"
	"strings"

	"github.com/oklog/ulid/v2"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/mcp/protocol"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// ErrExecuteUnavailable reports that this MCP server is not initialized for
// REST tool execution (e.g. MCP disabled or uninitialized test struct).
var ErrExecuteUnavailable = errors.New("mcp: tool execution unavailable")

// ExecuteToolRequest describes a REST POST /v1/tools/execute invocation routed
// through the MCP chain.
type ExecuteToolRequest struct {
	Tool          string
	Arguments     map[string]interface{}
	RawArguments  json.RawMessage
	DryRun        bool
	GetSchema     bool
	VirtualServer string
}

// ExecuteToolResult is the structured outcome of ExecuteToolHTTP.
type ExecuteToolResult struct {
	OK               bool                       `json:"ok"`
	Tool             string                     `json:"tool"`
	ServerID         string                     `json:"server_id,omitempty"`
	AppID            string                     `json:"app_id,omitempty"`
	Authenticated    bool                       `json:"-"`
	Description      string                     `json:"description,omitempty"`
	Title            string                     `json:"title,omitempty"`
	InputSchema      json.RawMessage            `json:"input_schema,omitempty"`
	Annotations      *ToolAnnotations           `json:"annotations,omitempty"`
	DryRun           bool                       `json:"dry_run,omitempty"`
	Validated        bool                       `json:"validated,omitempty"`
	RequiresApproval bool                       `json:"requires_approval,omitempty"`
	ApprovalRule     string                     `json:"approval_rule,omitempty"`
	IsError          bool                       `json:"is_error,omitempty"`
	Result           json.RawMessage            `json:"result,omitempty"`
	Meta             map[string]json.RawMessage `json:"meta,omitempty"`
	Denial           *Denial                    `json:"-"`
}

var toolsSchemaChain = []chainStep{
	{name: hookStartSpan, run: startSpan},
	{name: hookResolvePrincipal, run: resolvePrincipal},
	{name: hookParseAgent, run: parseAgent},
	{name: hookResolveTenant, run: resolveTenant},
	{name: hookResolveVirtualServer, run: resolveVirtualServer},
	{name: hookResolveMetaTool, run: resolveMetaTool},
	{name: hookAuthorizeTool, run: authorizeTool},
}

var toolsDryRunChain = []chainStep{
	{name: hookStartSpan, run: startSpan},
	{name: hookResolvePrincipal, run: resolvePrincipal},
	{name: hookParseAgent, run: parseAgent},
	{name: hookResolveTenant, run: resolveTenant},
	{name: hookResolveVirtualServer, run: resolveVirtualServer},
	{name: hookResolveMetaTool, run: resolveMetaTool},
	{name: hookAuthorizeTool, run: authorizeTool},
	{name: hookScopeMemory, run: scopeMemory},
	{name: hookValidateArgs, run: validateArgs},
	{name: hookCheckPin, run: checkPin},
}

func appIDForOrgServer(orgCfg *tenant.OrgConfig, serverID string) string {
	srvID := strings.TrimSpace(serverID)
	if orgCfg != nil && srvID != "" {
		if cfg, ok := orgCfg.MCPServer(srvID); ok {
			if ref := strings.TrimSpace(cfg.CatalogRef); ref != "" {
				if app, _, ok := strings.Cut(ref, "/"); ok && strings.TrimSpace(app) != "" {
					return strings.TrimSpace(app)
				}
			}
		}
	}
	return srvID
}

// ExecuteToolHTTP runs a REST /v1/tools/execute request through the MCP server”'s
// full authentication, ACL, policy, schema, pinning, approval, guardrail,
// budget, metering, and credential-injection chain.
func (s *Server) ExecuteToolHTTP(r *http.Request, req ExecuteToolRequest) (ExecuteToolResult, error) {
	if s == nil || s.registry == nil {
		return ExecuteToolResult{}, ErrExecuteUnavailable
	}
	if s.hostedAdmissionRequired() {
		return ExecuteToolResult{
			OK:   false,
			Tool: req.Tool,
			Denial: &Denial{
				Type:       models.ErrTypeServer,
				Code:       CodePolicyUnavailable,
				Message:    "hosted MCP admission is required; invoke this tool on the MCP endpoint",
				HTTPStatus: http.StatusServiceUnavailable,
			},
		}, nil
	}

	if req.VirtualServer != "" {
		r = WithVirtualServer(r, req.VirtualServer)
	}
	if models.GetRequestID(r.Context()) == "" {
		r = r.WithContext(models.WithRequestID(r.Context(), "mcp_"+ulid.Make().String()))
	}

	var (
		caller *callerAuth
		fail   *authFailure
	)
	if s.keyAuth == nil {
		if tuiKey := auth.BundleTUIPrincipal(r.Context()); tuiKey != nil {
			caller, fail = s.resolveBundleTUI(r, tuiKey)
		} else {
			caller = &callerAuth{anonymous: true}
		}
	} else {
		caller, fail = s.resolveCaller(r)
	}
	if fail != nil {
		return ExecuteToolResult{OK: false, Tool: req.Tool, Denial: s.denial(r, fail)}, nil
	}
	if check, ok := middleware.OrgAddressCheck(r.Context()); ok && !caller.anonymous && caller.principal.OrgID != "" {
		if apiErr := check(caller.principal.OrgID); apiErr != nil {
			return ExecuteToolResult{
				OK:   false,
				Tool: req.Tool,
				Denial: &Denial{
					Type:       apiErr.Type,
					Code:       apiErr.Code,
					Message:    apiErr.Message,
					HTTPStatus: apiErr.Status,
				},
			}, nil
		}
	}
	authenticated := !caller.anonymous && caller.principal.OrgID != ""

	ctx := withToolLists(withCallerAuth(r.Context(), caller), caller.allowedTools, caller.deniedTools)
	r = r.WithContext(ctx)

	argsMap := req.Arguments
	if argsMap == nil {
		argsMap = map[string]interface{}{}
	}
	rawArgs := req.RawArguments
	if len(rawArgs) == 0 {
		b, err := json.Marshal(argsMap)
		if err != nil {
			return ExecuteToolResult{
				OK:            false,
				Tool:          req.Tool,
				Authenticated: authenticated,
				Denial: &Denial{
					Type:       models.ErrTypeInvalidRequest,
					Code:       "invalid_arguments",
					Message:    "arguments must be valid JSON",
					HTTPStatus: http.StatusBadRequest,
				},
			}, nil
		}
		rawArgs = b
	}

	params, err := json.Marshal(struct {
		Name      string          `json:"name"`
		Arguments json.RawMessage `json:"arguments,omitempty"`
	}{Name: req.Tool, Arguments: rawArgs})
	if err != nil {
		return ExecuteToolResult{}, err
	}

	msg := &Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`"rest-exec"`),
		Method:  MethodToolsCall,
		Params:  params,
	}
	cc := s.newCallContext(r, msg, nil)
	defer cc.runFinalizers()
	cc.Tool.ExposedName = req.Tool
	cc.Args = rawArgs
	cc.legacy.arguments = argsMap

	buildMeta := func() (serverID, appID string) {
		serverID = cc.Upstream.ServerID
		if serverID == "" && cc.Decision != nil {
			if m, ok := cc.Decision.Metadata.(map[string]any); ok {
				if sid, _ := m["server_id"].(string); sid != "" {
					serverID = sid
				}
			}
		}
		appID = appIDForOrgServer(cc.OrgConfig, serverID)
		return serverID, appID
	}

	if req.GetSchema {
		s.runChain(cc, toolsSchemaChain)
		serverID, appID := buildMeta()
		if cc.Decision != nil {
			return ExecuteToolResult{
				OK:            false,
				Tool:          req.Tool,
				ServerID:      serverID,
				AppID:         appID,
				Authenticated: authenticated,
				Denial:        cc.Decision,
			}, nil
		}
		out := ExecuteToolResult{
			OK:            true,
			Tool:          cc.Tool.ExposedName,
			ServerID:      serverID,
			AppID:         appID,
			Authenticated: authenticated,
		}
		if cc.legacy.tool != nil {
			t := cc.legacy.tool.Tool
			out.Description = t.Description
			out.Title = t.Title
			out.InputSchema = t.InputSchema
			out.Annotations = t.Annotations
		}
		return out, nil
	}

	if req.DryRun {
		s.runChain(cc, toolsDryRunChain)
		serverID, appID := buildMeta()
		if cc.Decision != nil {
			return ExecuteToolResult{
				OK:            false,
				Tool:          req.Tool,
				ServerID:      serverID,
				AppID:         appID,
				Authenticated: authenticated,
				DryRun:        true,
				Denial:        cc.Decision,
			}, nil
		}
		out := ExecuteToolResult{
			OK:               true,
			Tool:             cc.Tool.ExposedName,
			ServerID:         serverID,
			AppID:            appID,
			Authenticated:    authenticated,
			DryRun:           true,
			Validated:        true,
			RequiresApproval: cc.PolicyApproval != "",
			ApprovalRule:     cc.PolicyApproval,
		}
		if cc.legacy.tool != nil {
			t := cc.legacy.tool.Tool
			out.Description = t.Description
			out.Title = t.Title
			out.InputSchema = t.InputSchema
			out.Annotations = t.Annotations
		}
		return out, nil
	}

	cc.retry = isParkedRetry(s, cc)
	s.runChain(cc, toolsCallChain)
	serverID, appID := buildMeta()
	if cc.Decision != nil {
		return ExecuteToolResult{
			OK:            false,
			Tool:          req.Tool,
			ServerID:      serverID,
			AppID:         appID,
			Authenticated: authenticated,
			Denial:        cc.Decision,
		}, nil
	}

	var typed any
	if cc.legacy.toolResult != nil {
		typed = cc.legacy.toolResult
	}
	result, err := upstreamResult(cc.Result, typed)
	if err != nil {
		return ExecuteToolResult{
			OK:            false,
			Tool:          cc.Tool.ExposedName,
			ServerID:      serverID,
			AppID:         appID,
			Authenticated: authenticated,
			Denial: &Denial{
				Type:       models.ErrTypeServer,
				Code:       "upstream_result_invalid",
				Message:    "failed to serialize tool result",
				HTTPStatus: http.StatusBadGateway,
			},
		}, nil
	}
	if len(result) == 0 {
		return ExecuteToolResult{
			OK:            false,
			Tool:          cc.Tool.ExposedName,
			ServerID:      serverID,
			AppID:         appID,
			Authenticated: authenticated,
			Denial: &Denial{
				Type:       models.ErrTypeServer,
				Code:       "empty_result",
				Message:    "tool call produced no result",
				HTTPStatus: http.StatusBadGateway,
			},
		}, nil
	}
	result = redactErrorText(result, cc.IsError)
	if d := s.guardSentResult(cc, result); d != nil {
		cc.Decision = d
		return ExecuteToolResult{
			OK:            false,
			Tool:          cc.Tool.ExposedName,
			ServerID:      serverID,
			AppID:         appID,
			Authenticated: authenticated,
			Denial:        d,
		}, nil
	}
	if note := s.deprecationNote(cc.Tool.ExposedName); note != "" {
		result = protocol.AppendTextContent(result, note)
	}

	return ExecuteToolResult{
		OK:            true,
		Tool:          cc.Tool.ExposedName,
		ServerID:      serverID,
		AppID:         appID,
		Authenticated: authenticated,
		DryRun:        false,
		IsError:       cc.IsError,
		Result:        result,
		Meta:          cc.ResponseMeta,
	}, nil
}
