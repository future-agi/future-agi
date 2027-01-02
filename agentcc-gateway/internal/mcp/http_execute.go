package mcp

import (
	"bytes"
	"encoding/json"
	"errors"
	"net/http"
	"net/url"
	"strings"

	"github.com/oklog/ulid/v2"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/mcp/contentbounds"
	"github.com/futureagi/agentcc-gateway/internal/mcp/contentpolicy"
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
	// ApprovalID and RawApprovalID forward an approval retry token into
	// params._meta["io.futureagi/approval_id"] so captureApprovalRetry claims
	// the approved record identically to POST /mcp.
	ApprovalID    string
	RawApprovalID json.RawMessage
	ApprovalIDSet bool
	// MCPEndpoint is the configured MCP base path (e.g. "/mcp") used to construct
	// canonical approval poll_url values (/mcp/approvals/<id> or
	// /mcp/v/<vs>/approvals/<id>).
	MCPEndpoint string
}

// ExecuteToolResult is the structured outcome of ExecuteToolHTTP.
type ExecuteToolResult struct {
	OK               bool                       `json:"ok"`
	Tool             string                     `json:"tool"`
	ServerID         string                     `json:"server_id,omitempty"`
	AppID            string                     `json:"app_id,omitempty"`
	Authenticated    bool                       `json:"-"`
	OrgID            string                     `json:"-"`
	KeyID            string                     `json:"-"`
	UserID           string                     `json:"-"`
	Groups           []string                   `json:"-"`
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

// toolsSchemaChain resolves caller identity, tenant/virtual server visibility,
// search-mode meta-tools, and tool ACLs without validating arguments or calling
// upstream.
var toolsSchemaChain = []chainStep{
	{name: hookStartSpan, run: startSpan},
	{name: hookResolvePrincipal, run: resolvePrincipal},
	{name: hookParseAgent, run: parseAgent},
	{name: hookResolveTenant, run: resolveTenant},
	{name: hookResolveVirtualServer, run: resolveVirtualServer},
	{name: hookResolveMetaTool, run: resolveMetaTool},
	{name: hookAuthorizeTool, run: authorizeTool},
}

// toolsDryRunChain validates authentication, virtual-server visibility, tool
// ACLs, memory scoping, argument JSON Schema, and tool-pinning status without
// creating approvals, taking credit/budget holds, or dispatching upstream.
// Gateway-answered search-mode meta-tools (search_tools / describe_tool)
// short-circuit after resolveMetaTool and are reported without upstream metadata.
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

// ExecuteToolHTTP runs a REST /v1/tools/execute request through the MCP server's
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

	// Clone the request with the canonical MCP resource path so approval poll
	// URLs point to /mcp/approvals/<id> (or /mcp/v/<vs>/approvals/<id>) and
	// OAuth audience checks match the MCP resource, never /v1/tools/execute.
	mcpPath := strings.TrimSpace(req.MCPEndpoint)
	if mcpPath == "" {
		mcpPath = "/mcp"
	}
	mcpPath = "/" + strings.TrimLeft(strings.TrimRight(mcpPath, "/"), "/")
	execPath := mcpPath
	if req.VirtualServer != "" {
		execPath = mcpPath + "/v/" + url.PathEscape(req.VirtualServer)
	}
	r = r.Clone(r.Context())
	if r.URL != nil {
		u := *r.URL
		u.Path = execPath
		u.RawPath = ""
		r.URL = &u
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
	orgID := caller.principal.OrgID
	keyID := caller.principal.KeyID
	userID := caller.principal.UserID
	groups := append([]string(nil), caller.principal.Groups...)

	baseResult := func() ExecuteToolResult {
		return ExecuteToolResult{
			Tool:          req.Tool,
			Authenticated: authenticated,
			OrgID:         orgID,
			KeyID:         keyID,
			UserID:        userID,
			Groups:        groups,
		}
	}

	ctx := withToolLists(withCallerAuth(r.Context(), caller), caller.allowedTools, caller.deniedTools)
	r = r.WithContext(ctx)

	argsMap := req.Arguments
	if argsMap == nil {
		argsMap = map[string]interface{}{}
	}
	rawArgs := req.RawArguments
	if len(bytes.TrimSpace(rawArgs)) > 0 && !bytes.Equal(bytes.TrimSpace(rawArgs), []byte("null")) {
		if err := contentpolicy.Object(rawArgs, s.protocolSettings().MaxBodyBytes); err != nil {
			code, msg := "invalid_arguments", "arguments must be a valid JSON object"
			status := http.StatusBadRequest
			var bound *contentbounds.Error
			if errors.As(err, &bound) {
				switch bound.Code() {
				case contentbounds.CodeDuplicateKey:
					code = "duplicate_json_key"
					msg = "arguments must not contain duplicate JSON keys"
				case contentbounds.CodeReadBytes:
					code = "request_too_large"
					msg = "arguments exceed maximum allowed size"
					status = http.StatusRequestEntityTooLarge
				}
			}
			out := baseResult()
			out.Denial = &Denial{
				Type:       models.ErrTypeInvalidRequest,
				Code:       code,
				Message:    msg,
				HTTPStatus: status,
			}
			return out, nil
		}
	} else {
		b, err := json.Marshal(argsMap)
		if err != nil {
			out := baseResult()
			out.Denial = &Denial{
				Type:       models.ErrTypeInvalidRequest,
				Code:       "invalid_arguments",
				Message:    "arguments must be valid JSON",
				HTTPStatus: http.StatusBadRequest,
			}
			return out, nil
		}
		rawArgs = b
	}

	var paramsMetaMap map[string]json.RawMessage
	if req.ApprovalIDSet || req.ApprovalID != "" {
		rawApproval := req.RawApprovalID
		if len(bytes.TrimSpace(rawApproval)) == 0 {
			encoded, err := json.Marshal(req.ApprovalID)
			if err != nil {
				return ExecuteToolResult{}, err
			}
			rawApproval = encoded
		}
		paramsMetaMap = map[string]json.RawMessage{
			approvalMetaKey: rawApproval,
		}
	}

	params, err := json.Marshal(struct {
		Name      string                     `json:"name"`
		Arguments json.RawMessage            `json:"arguments,omitempty"`
		Meta      map[string]json.RawMessage `json:"_meta,omitempty"`
	}{Name: req.Tool, Arguments: rawArgs, Meta: paramsMetaMap})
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
			out := baseResult()
			out.ServerID = serverID
			out.AppID = appID
			out.Denial = cc.Decision
			return out, nil
		}
		out := baseResult()
		out.OK = true
		out.Tool = cc.Tool.ExposedName
		if answeredByGateway(cc) {
			out.Description = "Gateway built-in virtual-server meta-tool"
			return out, nil
		}
		out.ServerID = serverID
		out.AppID = appID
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
			out := baseResult()
			out.ServerID = serverID
			out.AppID = appID
			out.DryRun = true
			out.Denial = cc.Decision
			return out, nil
		}
		out := baseResult()
		out.OK = true
		out.Tool = cc.Tool.ExposedName
		out.DryRun = true
		out.Validated = true
		if answeredByGateway(cc) {
			out.Description = "Gateway built-in virtual-server meta-tool"
			return out, nil
		}
		out.ServerID = serverID
		out.AppID = appID
		out.RequiresApproval = cc.PolicyApproval != ""
		out.ApprovalRule = cc.PolicyApproval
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
		out := baseResult()
		out.ServerID = serverID
		out.AppID = appID
		out.Denial = cc.Decision
		return out, nil
	}

	var typed any
	if cc.legacy.toolResult != nil {
		typed = cc.legacy.toolResult
	}
	result, err := upstreamResult(cc.Result, typed)
	if err != nil {
		out := baseResult()
		out.Tool = cc.Tool.ExposedName
		out.ServerID = serverID
		out.AppID = appID
		out.Denial = &Denial{
			Type:       models.ErrTypeServer,
			Code:       "upstream_result_invalid",
			Message:    "failed to serialize tool result",
			HTTPStatus: http.StatusBadGateway,
		}
		return out, nil
	}
	if len(result) == 0 {
		out := baseResult()
		out.Tool = cc.Tool.ExposedName
		out.ServerID = serverID
		out.AppID = appID
		out.Denial = &Denial{
			Type:       models.ErrTypeServer,
			Code:       "empty_result",
			Message:    "tool call produced no result",
			HTTPStatus: http.StatusBadGateway,
		}
		return out, nil
	}
	result = redactErrorText(result, cc.IsError)
	if d := s.guardSentResult(cc, result); d != nil {
		cc.Decision = d
		out := baseResult()
		out.Tool = cc.Tool.ExposedName
		out.ServerID = serverID
		out.AppID = appID
		out.Denial = d
		return out, nil
	}
	if note := s.deprecationNote(cc.Tool.ExposedName); note != "" {
		result = protocol.AppendTextContent(result, note)
	}

	out := baseResult()
	out.OK = true
	out.Tool = cc.Tool.ExposedName
	out.ServerID = serverID
	out.AppID = appID
	out.DryRun = false
	out.IsError = cc.IsError
	out.Result = result
	out.Meta = cc.ResponseMeta
	return out, nil
}
