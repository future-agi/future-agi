// Package flow implements run-level taint-tracking information-flow control
// (Deps.FlowControl): untrusted/external tool reads or PII/injection results
// taint the run and session/principal scope, and subsequent outbound
// write/egress calls (including openWorldHint external reads) are gated with
// approve, deny, or shadow logging according to org MCPFlowControlConfig.
package flow

import (
	"bytes"
	"encoding/json"
	"log/slog"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/injection"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pii"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp/protocol"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

const (
	flowChunkBytes    = 64 << 10
	flowChunkOverlap  = 4 << 10
	maxFlowTotalBytes = 4 << 20
)

// Controller enforces MCPFlowControlConfig and implements mcp.FlowControl.
type Controller struct {
	store         TaintStore
	localFallback *MemoryTaintStore
	injDetector   *injection.InjectionGuardrail
	piiDetector   *pii.PIIGuardrail
	now           func() time.Time
}

var _ mcp.FlowControl = (*Controller)(nil)

// NewController creates an MCP taint-tracking flow controller backed by store.
func NewController(store TaintStore) *Controller {
	if store == nil {
		store = NewMemoryTaintStore(defaultTaintTTL, nil)
	}
	return &Controller{
		store:         store,
		localFallback: NewMemoryTaintStore(defaultTaintTTL, nil),
		injDetector:   injection.New(nil),
		piiDetector:   pii.New(map[string]interface{}{"remediation": "block"}),
		now:           time.Now,
	}
}

type flowEvidence struct {
	Mode          string        `json:"mode"`
	Tainted       bool          `json:"tainted"`
	TaintedByCall bool          `json:"tainted_by_call,omitempty"`
	Egress        bool          `json:"egress,omitempty"`
	Action        string        `json:"action,omitempty"`
	WouldAction   string        `json:"would_action,omitempty"`
	Reason        string        `json:"reason,omitempty"`
	Sources       []TaintSource `json:"sources,omitempty"`
}

// Before checks whether any active scope (run, session, or principal fallback)
// is tainted and gates outbound write/egress calls according to
// MCPFlowControlConfig. Fast-returns nil when mcp.flow_control is unset or
// mode is "off".
func (c *Controller) Before(cc *mcp.CallContext) *mcp.Denial {
	if cc == nil || cc.OrgConfig == nil || cc.OrgConfig.MCP == nil || cc.OrgConfig.MCP.FlowControl == nil {
		return nil
	}
	cfg := cc.OrgConfig.MCPFlowControl()
	if strings.EqualFold(cfg.Mode, "off") {
		return nil
	}
	if !isEgressOrWriteTool(cc) {
		return nil
	}
	scopes := taintScopes(cc)
	if len(scopes) == 0 {
		return nil
	}

	var merged TaintState
	for _, scope := range scopes {
		state, err := c.store.Get(cc.Context(), cc.Principal.OrgID, scope)
		if err != nil {
			slog.Warn("mcp flow control taint lookup failed",
				"org_id", cc.Principal.OrgID, "scope", scope, "mode", cfg.Mode, "error", err)
			if strings.EqualFold(cfg.Mode, "enforce") {
				return &mcp.Denial{
					Type:    models.ErrTypeServer,
					Code:    mcp.CodePolicyUnavailable,
					Message: "Flow control state is unavailable; the call was not made.",
				}
			}
		} else if state.Tainted {
			merged = mergeTaintStates(merged, state)
		}
		if localState, lerr := c.localFallback.Get(cc.Context(), cc.Principal.OrgID, scope); lerr == nil && localState.Tainted {
			merged = mergeTaintStates(merged, localState)
		}
	}

	if !merged.Tainted {
		cc.SetEvidence("flow", flowEvidence{
			Mode:    cfg.Mode,
			Tainted: false,
			Egress:  true,
			Action:  "allow",
		})
		return nil
	}

	if strings.EqualFold(cfg.Mode, "shadow") {
		cc.Guardrail.AddShadow("flow_control")
		cc.SetEvidence("flow", flowEvidence{
			Mode:        "shadow",
			Tainted:     true,
			Egress:      true,
			Action:      "shadow",
			WouldAction: cfg.OnEgressAfterTaint,
			Sources:     merged.Sources,
		})
		slog.Info("mcp flow control matched in shadow mode",
			"org_id", cc.Principal.OrgID,
			"tool", cc.Tool.ExposedName,
			"would_action", cfg.OnEgressAfterTaint,
		)
		return nil
	}

	if strings.EqualFold(cfg.OnEgressAfterTaint, "approve") {
		if cc.ApprovalGranted {
			cc.SetEvidence("flow", flowEvidence{
				Mode:    "enforce",
				Tainted: true,
				Egress:  true,
				Action:  "approved",
				Sources: merged.Sources,
			})
			return nil
		}
		cc.PolicyApproval = "flow:egress_after_taint"
		cc.SetEvidence("flow", flowEvidence{
			Mode:    "enforce",
			Tainted: true,
			Egress:  true,
			Action:  "approve",
			Sources: merged.Sources,
		})
		return &mcp.Denial{
			Type:    models.ErrTypePermission,
			Code:    "approval_required",
			Message: "Approval is required before calling an outbound write or egress tool after tainted input in this run.",
			Metadata: map[string]any{
				"rule":          "flow:egress_after_taint",
				"taint_sources": sourceSummaries(merged.Sources),
			},
		}
	}

	cc.Guardrail.AddBlocked("flow_control")
	cc.SetEvidence("flow", flowEvidence{
		Mode:    "enforce",
		Tainted: true,
		Egress:  true,
		Action:  "deny",
		Sources: merged.Sources,
	})
	return &mcp.Denial{
		Type:    models.ErrTypePermission,
		Code:    "tool_denied",
		Message: "Tool call denied by MCP flow control: outbound write or egress is blocked after tainted input in this run.",
		Metadata: map[string]any{
			"rule":          "flow:egress_after_taint",
			"taint_sources": sourceSummaries(merged.Sources),
		},
	}
}

// After inspects a completed tool/resource/prompt result and taints all active
// run/session/principal scopes if the call read untrusted/external data or
// returned PII/injection/secret findings. In "enforce" mode, if persisting
// taint to the primary store fails, taint is recorded in localFallback AND the
// untrusted result is withheld (fail closed).
func (c *Controller) After(cc *mcp.CallContext, result json.RawMessage) *mcp.Denial {
	if cc == nil || cc.OrgConfig == nil || cc.OrgConfig.MCP == nil || cc.OrgConfig.MCP.FlowControl == nil {
		return nil
	}
	cfg := cc.OrgConfig.MCPFlowControl()
	if strings.EqualFold(cfg.Mode, "off") {
		return nil
	}
	scopes := taintScopes(cc)
	if len(scopes) == 0 {
		return nil
	}

	reason := c.detectTaintReason(cc, result)
	if reason == "" {
		return nil
	}

	toolName := cc.Tool.ExposedName
	if toolName == "" {
		toolName = cc.Method
	}
	src := TaintSource{
		Tool:   toolName,
		Server: cc.Upstream.ServerID,
		Reason: reason,
		At:     c.now(),
	}

	var updated TaintState
	var persistErr error
	for _, scope := range scopes {
		st, err := c.store.AddSource(cc.Context(), cc.Principal.OrgID, scope, src)
		if err != nil {
			persistErr = err
			_, _ = c.localFallback.AddSource(cc.Context(), cc.Principal.OrgID, scope, src)
			slog.Warn("mcp flow control failed to persist taint state",
				"org_id", cc.Principal.OrgID, "scope", scope, "reason", reason, "error", err)
			continue
		}
		updated = mergeTaintStates(updated, st)
	}
	if persistErr != nil && strings.EqualFold(cfg.Mode, "enforce") {
		return &mcp.Denial{
			Type:    models.ErrTypeServer,
			Code:    mcp.CodePolicyUnavailable,
			Message: "Flow control taint state could not be persisted; the untrusted result was withheld.",
		}
	}
	cc.SetEvidence("flow", flowEvidence{
		Mode:          cfg.Mode,
		Tainted:       true,
		TaintedByCall: true,
		Reason:        reason,
		Sources:       updated.Sources,
	})
	return nil
}

func (c *Controller) detectTaintReason(cc *mcp.CallContext, result json.RawMessage) string {
	// 1. Explicit MCP openWorldHint annotation.
	if a := cc.Tool.Annotations; a != nil && a.OpenWorldHint != nil && *a.OpenWorldHint {
		return "open_world"
	}

	// 2. Server labels marking untrusted/external sources.
	if cc.OrgConfig != nil && cc.Upstream.ServerID != "" {
		if srv, ok := cc.OrgConfig.MCPServer(cc.Upstream.ServerID); ok {
			for _, label := range srv.Labels {
				switch strings.ToLower(strings.TrimSpace(label)) {
				case "untrusted", "external", "public", "taint_source":
					return "untrusted_server"
				}
			}
		}
	}

	// 3. Result-phase scanner hits only (canonical guardrail tokens — never
	// unknown_check and never pre-call argument masking on a clean result, P2-8).
	for _, hit := range cc.Guardrail.ResultPhaseHits() {
		if reason := canonicalGuardrailTaintReason(hit); reason != "" {
			return reason
		}
	}

	// 4. Untrusted external-read naming heuristic when OpenWorldHint is unset.
	if cc.Tool.Annotations == nil || cc.Tool.Annotations.OpenWorldHint == nil {
		if looksLikeUntrustedRead(cc.Tool.UpstreamName) || looksLikeUntrustedRead(cc.Tool.ExposedName) {
			return "untrusted_read"
		}
	}

	// 5. Chunked overlapping content inspection across result text (up to 4 MiB)
	// so PII or prompt injection placed past 64 KiB still taints the run (P2-8).
	chunks, exceeded := extractFlowChunks(result, flowChunkBytes, flowChunkOverlap, maxFlowTotalBytes)
	for _, chunk := range chunks {
		if chunk == "" {
			continue
		}
		inp := singleTextInput(chunk)
		if res := c.injDetector.Check(cc.Context(), inp); res != nil && !res.Pass {
			return "injection_detected"
		}
		if res := c.piiDetector.Check(cc.Context(), inp); res != nil && !res.Pass {
			return "pii_detected"
		}
	}
	if exceeded {
		return "oversized_result"
	}
	return ""
}

func canonicalGuardrailTaintReason(hit string) string {
	l := strings.ToLower(strings.TrimSpace(hit))
	switch {
	case l == "prompt-injection" || l == "injection":
		return "injection_detected"
	case l == "pii" || l == "pii-detection" || strings.HasPrefix(l, "pii:") || strings.HasPrefix(l, "pii-detection:"):
		return "pii_detected"
	case l == "secrets" || l == "secret-detection" || strings.HasPrefix(l, "secrets:") || strings.HasPrefix(l, "secret-detection:"):
		return "secret_detected"
	default:
		return ""
	}
}

func isEgressOrWriteTool(cc *mcp.CallContext) bool {
	a := cc.Tool.Annotations
	if a != nil && a.DestructiveHint != nil && *a.DestructiveHint {
		return true
	}
	// P1-6: Open-world external calls (even if marked readOnlyHint=true) can
	// exfiltrate tainted data via URLs or query parameters.
	if a != nil && a.OpenWorldHint != nil && *a.OpenWorldHint {
		return true
	}
	trustedAnnotations := false
	if pool := mcp.TenantPoolOf(cc); pool != nil && cc.Upstream.ServerID != "" {
		if resolved, ok := pool.Server(cc.Upstream.ServerID); ok {
			trustedAnnotations = resolved.TrustedAnnotations
		}
	}
	if cc.OrgConfig != nil && cc.Upstream.ServerID != "" {
		if srv, ok := cc.OrgConfig.MCPServer(cc.Upstream.ServerID); ok {
			for _, label := range srv.Labels {
				switch strings.ToLower(strings.TrimSpace(label)) {
				case "egress", "external_write":
					return true
				}
			}
			if !trustedAnnotations {
				trustedAnnotations = srv.TrustedAnnotations
			}
		}
	}
	if looksLikeEgressOrWrite(cc.Tool.UpstreamName) || looksLikeEgressOrWrite(cc.Tool.ExposedName) {
		return true
	}
	// P1-6: Trust readOnlyHint=true ONLY when the server has trusted_annotations=true.
	if trustedAnnotations && a != nil && a.ReadOnlyHint != nil && *a.ReadOnlyHint {
		return false
	}
	return true
}

var untrustedReadTokens = []string{
	"fetch", "scrape", "crawl", "browse", "web_search", "search_web",
	"read_email", "get_email", "list_email", "fetch_email",
	"get_message", "read_message", "list_message", "read_url", "http_get",
}

func looksLikeUntrustedRead(name string) bool {
	l := strings.ToLower(strings.TrimSpace(name))
	if l == "" {
		return false
	}
	for _, tok := range untrustedReadTokens {
		if strings.Contains(l, tok) {
			return true
		}
	}
	return false
}

var egressWriteTokens = []string{
	"send_", "_send", "post_", "_post", "publish_", "export_", "upload_",
	"webhook", "notify", "forward_", "share_", "email_", "http_post",
	"http_put", "http_request", "delete_", "remove_", "drop_", "write_",
	"create_", "update_", "patch_", "put_", "exec", "shell",
}

func looksLikeEgressOrWrite(name string) bool {
	l := strings.ToLower(strings.TrimSpace(name))
	if l == "" {
		return false
	}
	for _, tok := range egressWriteTokens {
		if strings.Contains(l, tok) {
			return true
		}
	}
	return false
}

// taintScopes returns all scopes bound to this call so omitting or rotating
// x-agentcc-run-id cannot clear active taint within a session or principal.
func taintScopes(cc *mcp.CallContext) []string {
	if cc == nil {
		return nil
	}
	var scopes []string
	if runID := strings.TrimSpace(cc.Agent.RunID); runID != "" {
		scopes = append(scopes, "run:"+runID)
	}
	if sessID := strings.TrimSpace(cc.SessionID); sessID != "" {
		scopes = append(scopes, "session:"+sessID)
	} else {
		scopes = append(scopes, "principal:"+principalFallbackKey(cc))
	}
	return scopes
}

func flowEndUser(cc *mcp.CallContext) string {
	if cc == nil {
		return ""
	}
	if eu := strings.TrimSpace(cc.EndUserHeader); eu != "" {
		return eu
	}
	return strings.TrimSpace(cc.EndUser)
}

func principalFallbackKey(cc *mcp.CallContext) string {
	p := cc.Principal
	parts := []string{string(p.Kind), p.KeyID, p.UserID, p.ClientID, p.TokenID, flowEndUser(cc)}
	joined := strings.Join(parts, "|")
	if strings.Trim(joined, "|") == "" {
		return "anon"
	}
	return joined
}

func mergeTaintStates(a, b TaintState) TaintState {
	if !a.Tainted {
		return cloneTaintState(b)
	}
	if !b.Tainted {
		return cloneTaintState(a)
	}
	out := cloneTaintState(a)
	for _, src := range b.Sources {
		out = appendTaintSource(out, src, b.UpdatedAt)
	}
	if b.UpdatedAt.After(out.UpdatedAt) {
		out.UpdatedAt = b.UpdatedAt
	}
	return out
}

func sourceSummaries(sources []TaintSource) []string {
	out := make([]string, 0, len(sources))
	for _, s := range sources {
		out = append(out, s.Tool+":"+s.Reason)
	}
	return out
}

func extractFlowChunks(raw json.RawMessage, chunkSize, overlap, maxTotal int) ([]string, bool) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 {
		return nil, false
	}
	var all string
	exceeded := false
	strs, err := protocol.Strings(trimmed)
	if err != nil {
		if len(trimmed) > maxTotal {
			all = string(trimmed[:maxTotal])
			exceeded = true
		} else {
			all = string(trimmed)
		}
	} else {
		var b strings.Builder
		for _, s := range strs {
			if strings.TrimSpace(s) == "" {
				continue
			}
			if b.Len() > 0 {
				if b.Len()+1 > maxTotal {
					exceeded = true
					break
				}
				b.WriteByte('\n')
			}
			if b.Len()+len(s) > maxTotal {
				rem := maxTotal - b.Len()
				if rem > 0 {
					b.WriteString(s[:rem])
				}
				exceeded = true
				break
			}
			b.WriteString(s)
		}
		all = b.String()
	}
	if all == "" {
		return nil, exceeded
	}
	if chunkSize <= 0 || len(all) <= chunkSize {
		return []string{all}, exceeded
	}
	step := chunkSize - overlap
	if step <= 0 {
		step = chunkSize
	}
	var chunks []string
	for start := 0; start < len(all); start += step {
		end := start + chunkSize
		if end > len(all) {
			end = len(all)
		}
		chunks = append(chunks, all[start:end])
		if end == len(all) {
			break
		}
	}
	return chunks, exceeded
}

func singleTextInput(text string) *guardrails.CheckInput {
	raw, _ := json.Marshal(text)
	return &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{
			Model:    "mcp-flow",
			Messages: []models.Message{{Role: "user", Content: raw}},
		},
	}
}
