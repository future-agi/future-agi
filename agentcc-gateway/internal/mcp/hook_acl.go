package mcp

import (
	"context"
	"encoding/json"
	"fmt"
	"strconv"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/mcp/vserver"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Step 6 of the tools/call chain, and the access steps of resources/read and
// prompts/get (chain.go).
const (
	hookAuthorizeTool     = "authorizeTool"
	hookAuthorizeResource = "authorizeResource"
	hookAuthorizePrompt   = "authorizePrompt"
)

// HeaderMCPAllowTools narrows the tools of one request to its globs
// (comma-separated); it can never widen them.
const HeaderMCPAllowTools = "x-agentcc-mcp-allow-tools"

// The ids a tool_denied answer names in metadata.rule; access.rules[i] is
// vserver.RuleID and a tool policy's is "policy:<id>".
const (
	ruleAccessDefault = "access.default"
	ruleHeader        = "header"
	ruleCallback      = "callback"
	ruleKeyAllowed    = "key.mcp_allowed_tools"
	ruleKeyDenied     = "key.mcp_denied_tools"
)

// authorizeTool resolves the tool a call names and checks the caller may use
// it, then runs Deps.ToolPolicy.
//
// A tool the call cannot see answers like one that does not exist: -32602
// "Unknown tool" through a virtual server, today's -32601 on the legacy view.
// A quarantined newcomer called by its own name (no tool holds that exact
// name) answers in band with tool_quarantined {reason: collision}, but only
// to a caller the rules below would let use it; anyone else gets -32602.
// An unknown tool named with a member's exact "<key>__" prefix answers, to a
// caller the rules below would let use it, the refusal step 4 gave for the
// caller's credential on that member (personalRefusal), or, for a server the
// admission policy refuses now, the refusal every tool of it gets, with no
// connect link (heldRefusal); anyone else gets -32602.
// A tool it sees but a later rule refuses answers in band with tool_denied
// and metadata {rule, virtual_server}: access.default, access.rules[i], the
// key's MCP lists, the x-agentcc-mcp-allow-tools header, a callback token's
// allowed_tools, then the tool policy (deny is policy:<id>, approve sets
// cc.PolicyApproval). access.default alone never refuses the admin
// playground (callRefusal). On the legacy view the key's lists keep today's
// JSON-RPC refusal. Keep observeHook as its first statement.
func authorizeTool(s *Server, cc *CallContext) *Denial {
	observeHook(cc, hookAuthorizeTool)
	name := cc.Tool.ExposedName
	if v := callViewOf(cc); v != nil {
		e, ok := v.tools.Lookup(name)
		item := cc.legacy.listed
		if ok && item != nil && (e.Member.Server != item.server || e.Name != item.name) {
			// The admin chose a tool from the list, and the view gives its name to another one.
			ok = false
		}
		if !ok {
			if q, held := v.tools.Quarantined(name); held && v.callRefusal(cc, q) == "" {
				bindTool(cc, v.byRef[q.Ref()], q.Member.Account)
				d := toolQuarantined(name)
				if item != nil {
					return withAdminRule(cc, d, v.toolLeftOut(item))
				}
				return d
			}
			if key, tool, prefixed := strings.Cut(name, vserver.Separator); prefixed {
				refused := func(m vserver.Member) string {
					return v.callRefusal(cc, vserver.Entry{Tool: vserver.Tool{Member: m, Name: tool}, Exposed: name})
				}
				if d := v.personalRefusal(cc, key, refused); d != nil {
					return d
				}
				if d := v.heldRefusal(cc, key, refused); d != nil {
					return d
				}
			}
			d := &Denial{Type: models.ErrTypeInvalidRequest, Code: "tool_not_found", Message: "Unknown tool: " + name, RPCCode: ErrCodeInvalidParams}
			if item != nil {
				return withAdminRule(cc, d, v.toolLeftOut(item))
			}
			return d
		}
		bindTool(cc, v.byRef[e.Ref()], e.Member.Account)
		if rule := v.callRefusal(cc, e); rule != "" {
			return toolDenied(cc, rule)
		}
	} else {
		regTool, ok := s.registry.ResolveTool(name)
		if !ok {
			return rpcDenial(ErrCodeMethodNotFound, "tool_not_found", "tool not found: "+name)
		}
		bindTool(cc, regTool, "")
		if rule := checkToolKeyAccess(cc.Context(), name); rule != "" {
			d := rpcDenial(ErrCodeInvalidRequest, "tool_denied", toolDeniedMessage(name, rule))
			d.Type = models.ErrTypePermission
			return d
		}
		if rule := requestRefusal(cc, []string{regTool.Server + "/" + regTool.OrigName, name}); rule != "" {
			return toolDenied(cc, rule)
		}
	}
	switch dec := s.Deps().ToolPolicy.Evaluate(cc); dec.Effect {
	case PolicyDeny:
		return toolDenied(cc, "policy:"+dec.RuleID)
	case PolicyApprove:
		cc.PolicyApproval = dec.RuleID
	}
	return nil
}

// bindTool points the call at a resolved tool, for the upstream call, the
// guard scanner, managed billing, and the record.
func bindTool(cc *CallContext, rt *RegisteredTool, account string) {
	cc.legacy.tool = rt
	cc.Upstream.ServerID = rt.Server
	if isManagedUpstreamServer(cc, rt.Server) {
		cc.Upstream.Managed = true
	}
	cc.Tool.UpstreamName = rt.OrigName
	cc.Tool.Annotations = rt.Upstream.Annotations
	if account != "" {
		cc.Credential.Ref = account
	}
}

// isManagedUpstreamServer reports whether serverID resolves to a platform-managed
// MCP upstream (either a managed pool server such as fagi.* or an org server
// stamped managed_by_platform / billing_mode=managed by the control plane).
func isManagedUpstreamServer(cc *CallContext, serverID string) bool {
	if cc == nil || serverID == "" {
		return false
	}
	if cc.Upstream.Managed {
		return true
	}
	if pool := TenantPoolOf(cc); pool != nil {
		if ps, ok := pool.Server(serverID); ok && (ps.Managed || ps.Source == "managed") {
			return true
		}
	}
	if cc.OrgConfig != nil {
		if cfg, ok := cc.OrgConfig.MCPServer(serverID); ok {
			if cfg.ManagedByPlatform ||
				strings.EqualFold(cfg.BillingMode, BillingManaged) ||
				strings.EqualFold(cfg.CredentialMode, BillingManaged) ||
				strings.EqualFold(cfg.CredentialMode, "managed_vendor") {
				return true
			}
		}
	}
	return false
}

// toolNames are the forms a tool's lists and globs match. A deny matches
// any of them; an allow list an operator or org admin set matches only the
// forms no override can change, so an override never widens what such a
// list lets through.
type toolNames struct {
	stable []string // <member>/<tool>, <server>/<tool>, server<sep>tool, the default exposed name
	all    []string // stable plus the exposed name
}

func (v *callView) names(e vserver.Entry) toolNames {
	stable := append(e.Names(), e.Member.Server+v.sep+e.Name, vserver.EncodePrefixed(e.Member.Key(), e.Name))
	return toolNames{stable: stable, all: append(append([]string(nil), stable...), e.Exposed)}
}

// refusal returns the rule that refuses a tool the view exposes, or "".
func (v *callView) refusal(cc *CallContext, e vserver.Entry) string {
	if v.denyAll != "" {
		return v.denyAll
	}
	return v.ruleRefusal(cc, e)
}

// callRefusal is refusal for a tools/call. The admin playground's principal
// (AdminTestTool sets it; no network MCP caller can obtain it) is not refused
// by the compatibility view's access.default alone when the org stored no
// default: the deny an absent one falls back to is what a key bound to no
// virtual server may use, and the admin may call every org tool. A default
// the org stored ("deny") is its own decision and refuses the admin too.
// Every other rule still applies to it. tools/list keeps refusal, so what
// any principal lists is unchanged.
func (v *callView) callRefusal(cc *CallContext, e vserver.Entry) string {
	if rule := v.deniesAll(cc); rule != "" {
		return rule
	}
	return v.ruleRefusal(cc, e)
}

// deniesAll is the view's deny-all for one call, or "" (callRefusal says what
// the admin playground is let past).
func (v *callView) deniesAll(cc *CallContext) string {
	if v.denyAll == ruleAccessDefault && !v.denyAllStored && cc.Principal.Kind == PrincipalAdmin {
		return ""
	}
	return v.denyAll
}

// ruleRefusal is refusal past the view's deny-all: the access rules, the
// key's MCP lists, then the request's narrowing.
func (v *callView) ruleRefusal(cc *CallContext, e vserver.Entry) string {
	n := v.names(e)
	if rule := vserver.DeniedByRules(v.vs.Access.Rules, principalOf(cc), n.stable, n.all); rule != "" {
		return rule
	}
	allowed, _ := cc.Context().Value(ctxKeyAllowedTools).([]string)
	denied, _ := cc.Context().Value(ctxKeyDeniedTools).([]string)
	if len(allowed) > 0 && !anyListed(allowed, n.stable) {
		return ruleKeyAllowed
	}
	if anyListed(denied, n.all) {
		return ruleKeyDenied
	}
	return requestRefusal(cc, n.all)
}

// itemRefusal returns the rule that refuses a member's prompt or resource to
// the caller, or "": access.default on the compatibility view, else the
// access rules, judged as for a tool by <member>/<name> (and <server>/<name>
// for an account member), the deny side also by the exposed name. The key's
// MCP lists, the x-agentcc-mcp-allow-tools header and a callback token's
// allowed_tools name tools only, so they leave prompts and resources alone.
// The admin playground is let past a default nobody stored, as for a tool.
func (v *callView) itemRefusal(cc *CallContext, m vserver.Member, name, exposed string) string {
	if rule := v.deniesAll(cc); rule != "" {
		return rule
	}
	stable := vserver.Tool{Member: m, Name: name}.Names()
	return vserver.DeniedByRules(v.vs.Access.Rules, principalOf(cc), stable, append(append([]string(nil), stable...), exposed))
}

// requestRefusal is the narrowing a request carries in both views: the
// x-agentcc-mcp-allow-tools header, then a callback token's allowed_tools,
// which binds even when empty.
func requestRefusal(cc *CallContext, names []string) string {
	if vserver.Outside(headerAllowTools(cc), names...) {
		return ruleHeader
	}
	p := cc.Principal
	if p.Kind == PrincipalCallback || len(p.AllowedTools) > 0 {
		if !vserver.Any(p.AllowedTools, names...) {
			return ruleCallback
		}
	}
	return ""
}

func headerAllowTools(cc *CallContext) []string {
	r := cc.Request()
	if r == nil {
		return nil
	}
	var globs []string
	for _, v := range r.Header.Values(HeaderMCPAllowTools) {
		for _, g := range strings.Split(v, ",") {
			if g = strings.TrimSpace(g); g != "" {
				globs = append(globs, g)
			}
		}
	}
	return globs
}

// toolDenied is the in-band refusal of a tool the caller can see:
// metadata {rule, virtual_server}, with virtual_server only when the call
// has one (a compatibility or legacy view has none; mcp-denial-v1 types it
// as a string, so it is left out rather than sent as null).
func toolDenied(cc *CallContext, rule string) *Denial {
	meta := map[string]any{"rule": rule}
	if cc.VirtualServer != "" {
		meta["virtual_server"] = cc.VirtualServer
	}
	return &Denial{
		Type:     models.ErrTypePermission,
		Code:     "tool_denied",
		Message:  toolDeniedMessage(cc.Tool.ExposedName, rule),
		Metadata: meta,
	}
}

// accessRuleLabel is how the Deny rules tab numbers access.rules[n]: "#n+1"
// (an unparsable rule is named as written).
func accessRuleLabel(rule string) string {
	inner := strings.TrimSuffix(strings.TrimPrefix(rule, "access.rules["), "]")
	n, err := strconv.Atoi(inner)
	if err != nil || n < 0 {
		return rule
	}
	return "#" + strconv.Itoa(n+1)
}

// toolDeniedMessage describes the rule without echoing credentials, filter
// contents or claims. The legacy key denial uses the same wording but keeps
// its JSON-RPC envelope.
func toolDeniedMessage(tool, rule string) string {
	prefix := fmt.Sprintf("Tool %q was refused: ", tool)
	switch rule {
	case ruleAccessDefault:
		return prefix + "the organization's MCP access default (access.default) is Deny. " +
			"An Owner or Admin can allow this tool in Gateway > Settings > Deny rules by changing Default access under MCP access default to Allow, which opens every organization server to every key bound to no virtual server. " +
			"To allow it more narrowly, in Gateway > MCP > Virtual servers turn on Organization default for a virtual server that serves this tool, or add this key under Who can use it on one (that limits the server to the keys named there)."
	case ruleKeyAllowed:
		return prefix + "the API key's MCP allow list (key.mcp_allowed_tools) does not include it. " +
			"The list is set in the gateway's key configuration, not in the Console's key editor: ask the gateway operator to add the tool to the key's allow list, or call with an API key whose list includes it."
	case ruleKeyDenied:
		return prefix + "the API key's MCP deny list (key.mcp_denied_tools) blocks it. " +
			"The list is set in the gateway's key configuration, not in the Console's key editor: ask the gateway operator to remove the tool from the key's deny list, or call with an API key that does not deny it."
	case ruleHeader:
		return prefix + "this request's own " + HeaderMCPAllowTools + " header narrowed access. " +
			"The caller can widen it within what the API key allows."
	case ruleCallback:
		return prefix + "the callback token's allowed_tools claim does not include it. " +
			"Changing virtual servers cannot widen this token: ask the token issuer for a new token that allows this tool."
	}
	switch {
	case strings.HasPrefix(rule, "access.rules["):
		return prefix + "the virtual server access rule (" + rule + ") blocks it. " +
			"An Owner or Admin can allow this tool in Gateway > Settings > Deny rules by using Edit or Remove on rule " + accessRuleLabel(rule) + " of this virtual server under MCP access rules, " +
			"or give the caller access to another virtual server that serves this tool in Gateway > MCP > Virtual servers."
	case strings.HasPrefix(rule, "policy:"):
		return prefix + "the MCP tool policy rule (" + rule + ") blocks it. " +
			"Ask the gateway operator to allow this tool in that policy."
	default:
		return fmt.Sprintf("%sthe gateway access rule %q blocks it. Ask an Owner or Admin to review that rule.", prefix, rule)
	}
}

// toolQuarantined is the in-band refusal of a quarantined newcomer called by
// its name (reason collision): the name is held by an incumbent, so
// the newcomer is never served under it until an admin resolves the
// collision. mcp-denial-v1 allows only reason here: a collision has no
// revisions.
func toolQuarantined(name string) *Denial {
	return &Denial{
		Type:     models.ErrTypePermission,
		Code:     "tool_quarantined",
		Message:  fmt.Sprintf("tool %q is quarantined: its name collides with a tool already exposed", name),
		Metadata: map[string]any{"reason": vserver.ReasonCollision},
	}
}

// authorizeResource resolves the resource a resources/read names: a result
// handle (mcp://fagi/results/<id>) through Deps.ResultShaper, an
// mcp://<member>/<uri> name through the virtual server, else the registry's
// URI. An unknown or hidden one answers by era (resourceNotFound).
// Keep observeHook as its first statement.
func authorizeResource(s *Server, cc *CallContext) *Denial {
	observeHook(cc, hookAuthorizeResource)
	uri := cc.legacy.resourceURI
	if isResultHandle(uri) {
		raw, ok := s.Deps().ResultShaper.Read(cc, uri)
		if !ok {
			return resourceNotFound(cc, uri)
		}
		cc.Result = raw
		return nil
	}
	if v := callViewOf(cc); v != nil {
		m, res, ok := v.resource(uri)
		rule := ""
		if item := cc.legacy.listed; item != nil {
			if m, res, ok = v.listedResource(cc, item); !ok {
				rule = v.leftOut(item, nil)
			}
		}
		if ok {
			rule = v.itemRefusal(cc, m, res.URI, resourceName(m.Key(), res.URI))
		}
		if !ok || rule != "" {
			if rest, scheme := strings.CutPrefix(uri, resourceScheme); !ok && scheme {
				key, item, _ := strings.Cut(rest, "/")
				if d := v.personalRefusal(cc, key, func(m vserver.Member) string { return v.itemRefusal(cc, m, item, uri) }); d != nil {
					return d
				}
			}
			return withAdminRule(cc, resourceNotFound(cc, uri), rule)
		}
		cc.legacy.resource = &RegisteredResource{Server: m.Server, Resource: res}
		cc.legacy.resourceURI = res.URI // the upstream reads its own URI
		cc.Upstream.ServerID = m.Server
		if m.Account != "" {
			cc.Credential.Ref = m.Account
		}
		return nil
	}
	regRes, ok := s.registry.ResolveResource(uri)
	if !ok {
		return resourceNotFound(cc, uri)
	}
	cc.legacy.resource = regRes
	cc.Upstream.ServerID = regRes.Server
	return nil
}

// resourceNotFound is the answer to an unknown or hidden resource: -32602 on
// a 2026-07-28 request, -32002 on a legacy one (the spec moved the code).
func resourceNotFound(cc *CallContext, uri string) *Denial {
	code := errCodeResourceNotFoundLegacy
	if cc.Era == era2026 {
		code = ErrCodeInvalidParams
	}
	data, _ := json.Marshal(map[string]string{"uri": uri})
	return &Denial{Type: models.ErrTypeNotFound, Code: "resource_not_found", Message: "Resource not found", RPCCode: code, Data: data}
}

// withAdminRule names the access rule behind a "not found" to the admin
// playground, which may know that the item is there. Any other caller gets the
// same answer for an item that is hidden from it and for one that is not there.
func withAdminRule(cc *CallContext, d *Denial, rule string) *Denial {
	if rule != "" && cc.Principal.Kind == PrincipalAdmin {
		meta, _ := d.Metadata.(map[string]any)
		if meta == nil {
			meta = map[string]any{}
		}
		meta["rule"] = rule
		d.Metadata = meta
	}
	return d
}

// authorizePrompt resolves the prompt a prompts/get names: through the
// virtual server (-32602 "Unknown prompt" when it is not there or an access
// rule refuses it, so the two answer alike), else today's registry lookup.
// Keep observeHook as its first statement.
func authorizePrompt(s *Server, cc *CallContext) *Denial {
	observeHook(cc, hookAuthorizePrompt)
	name := cc.legacy.promptName
	if v := callViewOf(cc); v != nil {
		e, ok := v.prompts.Lookup(name)
		rule := ""
		// Of several prompts with this ref the served one opens.
		if item := cc.legacy.listed; item != nil && !(item.shared && ok && e.Member.Server == item.server) {
			if e, ok = v.listedPrompt(cc, item); !ok {
				rule = v.leftOut(item, v.prompts.Rejected)
			}
		}
		if ok {
			rule = v.itemRefusal(cc, e.Member, e.Name, e.Exposed)
		}
		if !ok || rule != "" {
			if key, prompt, prefixed := strings.Cut(name, vserver.Separator); !ok && prefixed {
				if d := v.personalRefusal(cc, key, func(m vserver.Member) string { return v.itemRefusal(cc, m, prompt, name) }); d != nil {
					return d
				}
			}
			d := &Denial{Type: models.ErrTypeInvalidRequest, Code: "prompt_not_found", Message: "Unknown prompt: " + name, RPCCode: ErrCodeInvalidParams}
			return withAdminRule(cc, d, rule)
		}
		// The upstream hook strips server<separator> to get the upstream name.
		cc.legacy.prompt = &RegisteredPrompt{Server: e.Member.Server, Prompt: Prompt{Name: e.Member.Server + s.registry.Separator() + e.Name}}
		cc.Upstream.ServerID = e.Member.Server
		if e.Member.Account != "" {
			cc.Credential.Ref = e.Member.Account
		}
		return nil
	}
	regPrompt, ok := s.registry.ResolvePrompt(name)
	if !ok {
		return rpcDenial(ErrCodeMethodNotFound, "prompt_not_found", "prompt not found: "+name)
	}
	cc.legacy.prompt = regPrompt
	cc.Upstream.ServerID = regPrompt.Server
	return nil
}

// allowAllTools is Deps.ToolPolicy's default: no policy, every call allowed.
type allowAllTools struct{}

func (allowAllTools) Evaluate(*CallContext) PolicyDecision {
	return PolicyDecision{Effect: PolicyAllow}
}

// checkToolKeyAccess returns the legacy API key rule that blocks the tool,
// or "" if the key allows it.
func checkToolKeyAccess(ctx context.Context, toolName string) string {
	allowed, _ := ctx.Value(ctxKeyAllowedTools).([]string)
	denied, _ := ctx.Value(ctxKeyDeniedTools).([]string)

	if len(allowed) > 0 && !stringInSlice(toolName, allowed) {
		return ruleKeyAllowed
	}
	if stringInSlice(toolName, denied) {
		return ruleKeyDenied
	}
	return ""
}

// anyListed reports whether list names any of names exactly.
func anyListed(list, names []string) bool {
	for _, n := range names {
		if stringInSlice(n, list) {
			return true
		}
	}
	return false
}

// stringInSlice checks if a string is present in a slice.
func stringInSlice(s string, list []string) bool {
	for _, item := range list {
		if item == s {
			return true
		}
	}
	return false
}
