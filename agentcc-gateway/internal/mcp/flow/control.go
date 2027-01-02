// Package flow implements run-level taint-tracking information-flow control
// (Deps.FlowControl): untrusted/external tool reads or PII/injection results
// taint the run, and subsequent outbound write/egress calls are gated with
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

const maxFlowInspectBytes = 64 << 10

// Controller enforces MCPFlowControlConfig and implements mcp.FlowControl.
type Controller struct {
	store       TaintStore
	injDetector *injection.InjectionGuardrail
	piiDetector *pii.PIIGuardrail
	now         func() time.Time
}

var _ mcp.FlowControl = (*Controller)(nil)

// NewController creates an MCP taint-tracking flow controller backed by store.
func NewController(store TaintStore) *Controller {
	if store == nil {
		store = NewMemoryTaintStore(defaultTaintTTL, nil)
	}
	return &Controller{
		store:       store,
		injDetector: injection.New(nil),
		piiDetector: pii.New(map[string]interface{}{"remediation": "block"}),
		now:         time.Now,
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

// Before checks whether the current run is tainted and gates outbound
// write/egress calls according to MCPFlowControlConfig.
// Fast-returns nil when mcp.flow_control is unset or mode is "off".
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
	runID := effectiveRunID(cc)
	if runID == "" {
		return nil
	}

	state, err := c.store.Get(cc.Context(), cc.Principal.OrgID, runID)
	if err != nil {
		slog.Warn("mcp flow control taint lookup failed",
			"org_id", cc.Principal.OrgID, "run_id", runID, "mode", cfg.Mode, "error", err)
		if strings.EqualFold(cfg.Mode, "enforce") {
			return &mcp.Denial{
				Type:    models.ErrTypeServer,
				Code:    mcp.CodePolicyUnavailable,
				Message: "Flow control state is unavailable; the call was not made.",
			}
		}
		return nil
	}

	if !state.Tainted {
		cc.SetEvidence("flow", flowEvidence{
			Mode:    cfg.Mode,
			Tainted: false,
			Egress:  true,
			Action:  "allow",
		})
		return nil
	}

	// Run is tainted and tool performs an outbound write or egress.
	if strings.EqualFold(cfg.Mode, "shadow") {
		cc.Guardrail.AddShadow("flow_control")
		cc.SetEvidence("flow", flowEvidence{
			Mode:        "shadow",
			Tainted:     true,
			Egress:      true,
			Action:      "shadow",
			WouldAction: cfg.OnEgressAfterTaint,
			Sources:     state.Sources,
		})
		slog.Info("mcp flow control matched in shadow mode",
			"org_id", cc.Principal.OrgID,
			"run_id", runID,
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
				Sources: state.Sources,
			})
			return nil
		}
		cc.PolicyApproval = "flow:egress_after_taint"
		cc.SetEvidence("flow", flowEvidence{
			Mode:    "enforce",
			Tainted: true,
			Egress:  true,
			Action:  "approve",
			Sources: state.Sources,
		})
		return &mcp.Denial{
			Type:    models.ErrTypePermission,
			Code:    "approval_required",
			Message: "Approval is required before calling an outbound write or egress tool after tainted input in this run.",
			Metadata: map[string]any{
				"rule":          "flow:egress_after_taint",
				"taint_sources": sourceSummaries(state.Sources),
			},
		}
	}

	// Default / explicit "deny" (fail closed on unknown action).
	cc.Guardrail.AddBlocked("flow_control")
	cc.SetEvidence("flow", flowEvidence{
		Mode:    "enforce",
		Tainted: true,
		Egress:  true,
		Action:  "deny",
		Sources: state.Sources,
	})
	return &mcp.Denial{
		Type:    models.ErrTypePermission,
		Code:    "tool_denied",
		Message: "Tool call denied by MCP flow control: outbound write or egress is blocked after tainted input in this run.",
		Metadata: map[string]any{
			"rule":          "flow:egress_after_taint",
			"taint_sources": sourceSummaries(state.Sources),
		},
	}
}

// After inspects a completed tool call and taints the run if the tool read
// untrusted/external data (openWorldHint, untrusted server/read) or returned
// PII/injection/secret findings.
func (c *Controller) After(cc *mcp.CallContext, result json.RawMessage) *mcp.Denial {
	if cc == nil || cc.OrgConfig == nil || cc.OrgConfig.MCP == nil || cc.OrgConfig.MCP.FlowControl == nil {
		return nil
	}
	cfg := cc.OrgConfig.MCPFlowControl()
	if strings.EqualFold(cfg.Mode, "off") {
		return nil
	}
	runID := effectiveRunID(cc)
	if runID == "" {
		return nil
	}

	reason := c.detectTaintReason(cc, result)
	if reason == "" {
		return nil
	}

	src := TaintSource{
		Tool:   cc.Tool.ExposedName,
		Server: cc.Upstream.ServerID,
		Reason: reason,
		At:     c.now(),
	}
	updated, err := c.store.AddSource(cc.Context(), cc.Principal.OrgID, runID, src)
	if err != nil {
		slog.Warn("mcp flow control failed to persist taint state",
			"org_id", cc.Principal.OrgID, "run_id", runID, "reason", reason, "error", err)
		return nil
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

	// 3. Prior scanner hits (PII, injection, secrets) in this call.
	for _, list := range [][]string{cc.Guardrail.Blocked, cc.Guardrail.Masked, cc.Guardrail.Shadow} {
		for _, hit := range list {
			l := strings.ToLower(hit)
			switch {
			case strings.Contains(l, "injection"):
				return "injection_detected"
			case strings.Contains(l, "pii"):
				return "pii_detected"
			case strings.Contains(l, "secret"):
				return "secret_detected"
			}
		}
	}

	// 4. Untrusted external-read naming heuristic when OpenWorldHint is unset.
	if cc.Tool.Annotations == nil || cc.Tool.Annotations.OpenWorldHint == nil {
		if looksLikeUntrustedRead(cc.Tool.UpstreamName) || looksLikeUntrustedRead(cc.Tool.ExposedName) {
			return "untrusted_read"
		}
	}

	// 5. Lightweight bounded content check for prompt injection or PII in result.
	if text := extractBoundedText(result, maxFlowInspectBytes); text != "" {
		inp := singleTextInput(text)
		if res := c.injDetector.Check(cc.Context(), inp); res != nil && !res.Pass {
			return "injection_detected"
		}
		if res := c.piiDetector.Check(cc.Context(), inp); res != nil && !res.Pass {
			return "pii_detected"
		}
	}
	return ""
}

func isEgressOrWriteTool(cc *mcp.CallContext) bool {
	a := cc.Tool.Annotations
	if a != nil && a.DestructiveHint != nil && *a.DestructiveHint {
		return true
	}
	if cc.OrgConfig != nil && cc.Upstream.ServerID != "" {
		if srv, ok := cc.OrgConfig.MCPServer(cc.Upstream.ServerID); ok {
			for _, label := range srv.Labels {
				switch strings.ToLower(strings.TrimSpace(label)) {
				case "egress", "external_write":
					return true
				}
			}
			// Explicit readOnlyHint=true on a server with trusted annotations is safe.
			if srv.TrustedAnnotations && a != nil && a.ReadOnlyHint != nil && *a.ReadOnlyHint {
				return false
			}
		}
	}
	if looksLikeEgressOrWrite(cc.Tool.UpstreamName) || looksLikeEgressOrWrite(cc.Tool.ExposedName) {
		return true
	}
	if a != nil && a.ReadOnlyHint != nil && *a.ReadOnlyHint {
		return false
	}
	// Undeclared mutation semantics default to write/egress (fail-safe).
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

func effectiveRunID(cc *mcp.CallContext) string {
	if cc == nil {
		return ""
	}
	if id := strings.TrimSpace(cc.Agent.RunID); id != "" {
		return id
	}
	return strings.TrimSpace(cc.SessionID)
}

func sourceSummaries(sources []TaintSource) []string {
	out := make([]string, 0, len(sources))
	for _, s := range sources {
		out = append(out, s.Tool+":"+s.Reason)
	}
	return out
}

func extractBoundedText(raw json.RawMessage, limit int) string {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 {
		return ""
	}
	strs, err := protocol.Strings(trimmed)
	if err != nil {
		if len(trimmed) > limit {
			return string(trimmed[:limit])
		}
		return string(trimmed)
	}
	var b strings.Builder
	for _, s := range strs {
		if strings.TrimSpace(s) == "" {
			continue
		}
		if b.Len() > 0 {
			b.WriteByte('\n')
		}
		if b.Len()+len(s) > limit {
			rem := limit - b.Len()
			if rem > 0 {
				b.WriteString(s[:rem])
			}
			break
		}
		b.WriteString(s)
	}
	return b.String()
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
