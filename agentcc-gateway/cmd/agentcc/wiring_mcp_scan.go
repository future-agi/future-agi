package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"strings"
	"sync/atomic"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/futureagi"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/injection"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/mcpsec"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/orgfactory"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pii"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/secrets"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/webhook"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp/contentpolicy"
	"github.com/futureagi/agentcc-gateway/internal/mcp/egress"
	"github.com/futureagi/agentcc-gateway/internal/mcp/protocol"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	// MetaKeyScanWarning is placed in a tool's _meta when tools/list scanning
	// flags a suspicious description in warn or shadow mode.
	metaKeyScanWarning = protocol.GatewayMetaPrefix + "scan_warning"

	// maxScanTextBytes bounds extracted text passed to regex/model scanners.
	maxScanTextBytes = 512 << 10
)

type scannerHolder struct {
	s mcp.Scanner
}

// MCPFirewallScanner is a composite mcp.Scanner driven by org MCPScanningConfig.
// When mcp.scanning is unset, it delegates strictly to the base guardScanner
// with zero overhead and zero behavior change.
type MCPFirewallScanner struct {
	basePtr      atomic.Pointer[scannerHolder]
	egressDialer *egress.Dialer
	factory      guardrails.DynamicFactory

	defaultInjection     *injection.InjectionGuardrail
	defaultMCPSec        *mcpsec.ToolGuard
	defaultPIIBlock      *pii.PIIGuardrail
	defaultPIIMask       *pii.PIIGuardrail
	defaultPIIRedact     *pii.PIIGuardrail
	defaultPIIHash       *pii.PIIGuardrail
	defaultSecretsBlock  *secrets.SecretsGuardrail
	defaultSecretsRedact *secrets.SecretsGuardrail
}

// initMCPScan is the MCP wiring step "scan" (mcpWiringOrder).
func initMCPScan(d *wiringDeps, deps *mcp.Deps) error {
	if d.cfg == nil || !d.cfg.MCP.Enabled {
		return nil
	}
	var dialer *egress.Dialer
	if ed, ok := deps.Dialer.(*egress.Dialer); ok && ed != nil {
		dialer = ed
	} else {
		var err error
		dialer, err = egress.New(egress.Options{PrivateAllow: d.cfg.MCP.Egress.PrivateAllow})
		if err != nil {
			return fmt.Errorf("mcp scan egress dialer: %w", err)
		}
	}
	scanner := newMCPFirewallScanner(dialer)
	deps.Scanner = scanner
	d.afterServer(func() error {
		if d.server != nil {
			if srv := d.server.MCP(); srv != nil {
				scanner.SetBase(srv.DefaultScanner())
			}
		}
		return nil
	})
	return nil
}

func newMCPFirewallScanner(dialer *egress.Dialer) *MCPFirewallScanner {
	return &MCPFirewallScanner{
		egressDialer:         dialer,
		factory:              orgfactory.New(dialer),
		defaultInjection:     injection.New(nil),
		defaultMCPSec:        mcpsec.NewToolGuard(map[string]interface{}{"validate_inputs": true, "validate_outputs": true}),
		defaultPIIBlock:      pii.New(map[string]interface{}{"remediation": "block"}),
		defaultPIIMask:       pii.New(map[string]interface{}{"remediation": "mask"}),
		defaultPIIRedact:     pii.New(map[string]interface{}{"remediation": "redact"}),
		defaultPIIHash:       pii.New(map[string]interface{}{"remediation": "hash"}),
		defaultSecretsBlock:  secrets.New(map[string]interface{}{"remediation": "block"}),
		defaultSecretsRedact: secrets.New(map[string]interface{}{"remediation": "redact"}),
	}
}

// SetBase attaches the server's default guardScanner so existing static/org
// mcpsec checks always execute before MCP scanning rules.
func (s *MCPFirewallScanner) SetBase(base mcp.Scanner) {
	if base == nil {
		return
	}
	s.basePtr.Store(&scannerHolder{s: base})
}

func (s *MCPFirewallScanner) base() mcp.Scanner {
	if h := s.basePtr.Load(); h != nil {
		return h.s
	}
	return nil
}

// ScanList scans tools/list descriptions for prompt injection according to
// cc.OrgConfig.MCP.Scanning.Descriptions ("off" | "warn" | "block").
func (s *MCPFirewallScanner) ScanList(cc *mcp.CallContext, tools []mcp.Tool) []mcp.Tool {
	if b := s.base(); b != nil {
		tools = b.ScanList(cc, tools)
	}
	if len(tools) == 0 || cc == nil || cc.OrgConfig == nil || cc.OrgConfig.MCP == nil || cc.OrgConfig.MCP.Scanning == nil {
		return tools
	}
	cfg := cc.OrgConfig.MCPScanning()
	if cfg.Descriptions == "off" {
		return tools
	}

	ctx := cc.Context()
	out := make([]mcp.Tool, 0, len(tools))
	for _, tool := range tools {
		text := collectToolDescriptionText(tool)
		if text == "" {
			out = append(out, tool)
			continue
		}
		res := s.defaultInjection.Check(ctx, singleTextCheckInput(text))
		if res == nil || res.Pass {
			out = append(out, tool)
			continue
		}
		if cfg.Descriptions == "block" && !cfg.Shadow {
			slog.Warn("mcp tool description blocked by injection scan",
				"tool", tool.Name,
				"org_id", cc.Principal.OrgID,
				"score", res.Score,
			)
			continue
		}
		// warn or shadow mode: retain tool and annotate _meta["io.futureagi/scan_warning"].
		warnPayload, err := json.Marshal(map[string]any{
			"check":   "prompt-injection",
			"score":   res.Score,
			"message": res.Message,
			"shadow":  cfg.Shadow,
		})
		if err == nil {
			clonedMeta := make(map[string]json.RawMessage, len(tool.GatewayMeta)+1)
			for k, v := range tool.GatewayMeta {
				clonedMeta[k] = v
			}
			clonedMeta[metaKeyScanWarning] = warnPayload
			tool.GatewayMeta = clonedMeta
		}
		out = append(out, tool)
	}
	return out
}

// ScanArgs runs pre-execution firewall checks on tool arguments.
func (s *MCPFirewallScanner) ScanArgs(cc *mcp.CallContext) *mcp.Denial {
	if b := s.base(); b != nil {
		if d := b.ScanArgs(cc); d != nil {
			return d
		}
	}
	if cc == nil || cc.OrgConfig == nil || cc.OrgConfig.MCP == nil || cc.OrgConfig.MCP.Scanning == nil {
		return nil
	}
	cfg := cc.OrgConfig.MCPScanning()
	if len(cfg.Arguments) == 0 {
		return nil
	}
	return s.runChecks(cc, true, cfg.Arguments, cfg.Shadow)
}

// ScanResult runs post-execution firewall checks on tool, resource, and prompt
// results.
func (s *MCPFirewallScanner) ScanResult(cc *mcp.CallContext) *mcp.Denial {
	if b := s.base(); b != nil {
		if d := b.ScanResult(cc); d != nil {
			return d
		}
	}
	if cc == nil || cc.OrgConfig == nil || cc.OrgConfig.MCP == nil || cc.OrgConfig.MCP.Scanning == nil {
		return nil
	}
	cfg := cc.OrgConfig.MCPScanning()
	if len(cfg.Results) == 0 {
		return nil
	}
	return s.runChecks(cc, false, cfg.Results, cfg.Shadow)
}

func (s *MCPFirewallScanner) runChecks(cc *mcp.CallContext, isPre bool, checkNames []string, shadow bool) *mcp.Denial {
	denialCode := "tool_result_blocked"
	eventName := "after_execute"
	if isPre {
		denialCode = "tool_call_blocked"
		eventName = "before_execute"
	}

	for _, rawName := range checkNames {
		name := strings.TrimSpace(rawName)
		if name == "" {
			continue
		}
		orgCheck := lookupOrgGuardrailCheck(cc.OrgConfig, name)
		if orgCheck != nil && !orgCheck.Enabled {
			continue
		}
		if d := s.runSingleCheck(cc, isPre, eventName, denialCode, name, orgCheck, shadow); d != nil {
			return d
		}
	}
	return nil
}

func (s *MCPFirewallScanner) runSingleCheck(
	cc *mcp.CallContext,
	isPre bool,
	eventName, denialCode, name string,
	orgCheck *tenant.GuardrailCheck,
	shadow bool,
) *mcp.Denial {
	lower := strings.ToLower(name)
	ctx := cc.Context()

	// 1. Built-in mcpsec / toolguard regex check.
	if lower == "mcpsec" || lower == "toolguard" {
		cc.Guardrail.AddChecked(name)
		guard := s.defaultMCPSec
		if orgCheck != nil && len(orgCheck.Config) > 0 {
			guard = mcpsec.NewToolGuard(orgCheck.Config)
		}
		var verdict mcp.GuardVerdict
		if isPre {
			argsMap := decodeArgsMap(cc.Args)
			verdict = guard.JudgePre(cc.Tool.ExposedName, cc.Upstream.ServerID, argsMap)
		} else {
			verdict = guard.JudgePost(cc.Tool.ExposedName, cc.Upstream.ServerID, buildResultForMCPSec(cc.Result))
		}
		if verdict.Reason != "" {
			return recordOrBlock(cc, name, denialCode, verdict.Reason, shadow)
		}
		return nil
	}

	// 2. Prompt injection check.
	if lower == "prompt-injection" || lower == "injection" {
		cc.Guardrail.AddChecked(name)
		inj := s.defaultInjection
		if orgCheck != nil && len(orgCheck.Config) > 0 {
			inj = injection.New(orgCheck.Config)
		}
		raw := payloadBytes(cc, isPre)
		text := extractStringsFromJSON(raw, maxScanTextBytes)
		if text == "" {
			return nil
		}
		res := inj.Check(ctx, singleTextCheckInput(text))
		if res != nil && (res.Err != nil || !res.Pass) {
			msg := res.Message
			if msg == "" {
				msg = "prompt injection detected"
			}
			return recordOrBlock(cc, name, denialCode, msg, shadow)
		}
		return nil
	}

	// 3. PII check (block OR inline mask/redact/hash).
	if lower == "pii" || lower == "pii-detection" || strings.HasPrefix(lower, "pii:") {
		cc.Guardrail.AddChecked(name)
		mode := resolvePIIMode(lower, orgCheck)
		g := s.piiGuardrail(mode, orgCheck)
		return s.runPIICheck(ctx, cc, isPre, name, denialCode, mode, g, shadow)
	}

	// 4. Secrets check (block OR inline redact).
	if lower == "secrets" || lower == "secret-detection" || strings.HasPrefix(lower, "secrets:") {
		cc.Guardrail.AddChecked(name)
		mode := resolveSecretsMode(lower, orgCheck)
		g := s.secretsGuardrail(mode, orgCheck)
		return s.runSecretsCheck(ctx, cc, isPre, name, denialCode, mode, g, shadow)
	}

	// 5. Named org check in cc.OrgConfig.Guardrails.Checks.
	if orgCheck != nil {
		// 5a. External webhook guardrail (Continue / Block / Override).
		if webhook.IsWebhookConfig(orgCheck.Config) {
			cc.Guardrail.AddChecked(name)
			wh := webhook.New(name, orgCheck.Config, s.egressDialer)
			return s.runWebhookCheck(ctx, cc, isPre, eventName, name, denialCode, wh, shadow)
		}
		// 5b. Future AGI semantic / custom natural-language condition guardrail.
		if futureagi.IsFutureAGIConfig(orgCheck.Config) {
			cc.Guardrail.AddChecked(name)
			fg := futureagi.New(name, orgCheck.Config, s.egressDialer)
			return s.runFutureAGICheck(ctx, cc, isPre, name, denialCode, orgCheck.Config, fg, shadow)
		}
		// 5c. Any other org guardrail built through orgfactory.
		if s.factory != nil {
			if g := s.factory(name, orgCheck.Config); g != nil {
				cc.Guardrail.AddChecked(name)
				text := extractStringsFromJSON(payloadBytes(cc, isPre), maxScanTextBytes)
				if text == "" {
					return nil
				}
				res := g.Check(ctx, singleTextCheckInput(text))
				if res != nil && (res.Err != nil || !res.Pass) {
					msg := res.Message
					if msg == "" {
						msg = fmt.Sprintf("guardrail %q blocked payload", name)
					}
					return recordOrBlock(cc, name, denialCode, msg, shadow)
				}
				return nil
			}
		}
	}

	// Fail closed on unknown / unconfigured check names.
	cc.Guardrail.AddChecked(name)
	return recordOrBlock(cc, name, denialCode, fmt.Sprintf("unknown MCP scan check %q", name), shadow)
}

func (s *MCPFirewallScanner) runPIICheck(
	ctx context.Context,
	cc *mcp.CallContext,
	isPre bool,
	name, denialCode, mode string,
	g *pii.PIIGuardrail,
	shadow bool,
) *mcp.Denial {
	raw := payloadBytes(cc, isPre)
	if len(bytes.TrimSpace(raw)) == 0 {
		return nil
	}
	if mode == "block" {
		text := extractStringsFromJSON(raw, maxScanTextBytes)
		if text == "" {
			return nil
		}
		res := g.Check(ctx, singleTextCheckInput(text))
		if res != nil && (res.Err != nil || !res.Pass) {
			msg := res.Message
			if msg == "" {
				msg = "PII detected in MCP payload"
			}
			return recordOrBlock(cc, name, denialCode, msg, shadow)
		}
		return nil
	}

	// Inline mask / redact / hash remediation over JSON string values.
	var detected bool
	var checkErr error
	rewritten, changed, err := rewriteJSONStrings(raw, func(text string) (string, bool) {
		if checkErr != nil || strings.TrimSpace(text) == "" {
			return text, false
		}
		inp := singleTextCheckInput(text)
		res := g.Check(ctx, inp)
		if res == nil {
			return text, false
		}
		if res.Err != nil {
			checkErr = res.Err
			return text, false
		}
		updated := extractSingleText(inp)
		if updated != text || res.InputRewritten || !res.Pass {
			detected = true
			if updated != text {
				return updated, true
			}
		}
		return text, false
	})
	if checkErr != nil {
		return recordOrBlock(cc, name, denialCode, "PII scan failed: "+checkErr.Error(), shadow)
	}
	if err != nil {
		return recordOrBlock(cc, name, denialCode, "PII payload rewrite failed", shadow)
	}
	if !detected {
		return nil
	}
	if shadow {
		cc.Guardrail.AddShadow(name)
		return nil
	}
	if changed {
		if err := applyRewrittenPayload(cc, isPre, rewritten); err != nil {
			return recordOrBlock(cc, name, denialCode, "failed to apply PII redaction: "+err.Error(), false)
		}
	}
	cc.Guardrail.AddMasked(name)
	return nil
}

func (s *MCPFirewallScanner) runSecretsCheck(
	ctx context.Context,
	cc *mcp.CallContext,
	isPre bool,
	name, denialCode, mode string,
	g *secrets.SecretsGuardrail,
	shadow bool,
) *mcp.Denial {
	raw := payloadBytes(cc, isPre)
	if len(bytes.TrimSpace(raw)) == 0 {
		return nil
	}
	if mode == "block" {
		text := extractStringsFromJSON(raw, maxScanTextBytes)
		if text == "" {
			return nil
		}
		res := g.Check(ctx, singleTextCheckInput(text))
		if res != nil && (res.Err != nil || !res.Pass) {
			msg := res.Message
			if msg == "" {
				msg = "secret detected in MCP payload"
			}
			return recordOrBlock(cc, name, denialCode, msg, shadow)
		}
		return nil
	}

	var detected bool
	var checkErr error
	rewritten, changed, err := rewriteJSONStrings(raw, func(text string) (string, bool) {
		if checkErr != nil || strings.TrimSpace(text) == "" {
			return text, false
		}
		inp := singleTextCheckInput(text)
		inp.Action = guardrails.ActionRedact
		res := g.Check(ctx, inp)
		if res == nil {
			return text, false
		}
		if res.Err != nil {
			checkErr = res.Err
			return text, false
		}
		updated := extractSingleText(inp)
		if updated != text || res.InputRewritten || !res.Pass {
			detected = true
			if updated != text {
				return updated, true
			}
		}
		return text, false
	})
	if checkErr != nil {
		return recordOrBlock(cc, name, denialCode, "secret scan failed: "+checkErr.Error(), shadow)
	}
	if err != nil {
		return recordOrBlock(cc, name, denialCode, "secret payload rewrite failed", shadow)
	}
	if !detected {
		return nil
	}
	if shadow {
		cc.Guardrail.AddShadow(name)
		return nil
	}
	if changed {
		if err := applyRewrittenPayload(cc, isPre, rewritten); err != nil {
			return recordOrBlock(cc, name, denialCode, "failed to apply secret redaction: "+err.Error(), false)
		}
	}
	cc.Guardrail.AddMasked(name)
	return nil
}

func (s *MCPFirewallScanner) runWebhookCheck(
	ctx context.Context,
	cc *mcp.CallContext,
	isPre bool,
	eventName, name, denialCode string,
	wh *webhook.WebhookGuardrail,
	shadow bool,
) *mcp.Denial {
	payload := webhook.MCPHookPayload{
		Event:    eventName,
		Tool:     cc.Tool.ExposedName,
		ServerID: cc.Upstream.ServerID,
		Metadata: map[string]string{
			"org_id":         cc.Principal.OrgID,
			"auth_key_id":    cc.Principal.KeyID,
			"agent_id":       cc.Agent.AgentID,
			"run_id":         cc.Agent.RunID,
			"virtual_server": cc.VirtualServer,
		},
	}
	if isPre {
		payload.Arguments = cc.Args
	} else {
		payload.Arguments = cc.Args
		payload.Result = cc.Result
	}
	verdict, err := wh.CheckMCP(ctx, payload)
	if err != nil {
		return recordOrBlock(cc, name, denialCode, "webhook guardrail error: "+err.Error(), shadow)
	}
	switch verdict.Action {
	case webhook.ActionContinue:
		return nil
	case webhook.ActionBlock:
		msg := verdict.Message
		if msg == "" {
			msg = fmt.Sprintf("blocked by webhook %q", name)
		}
		return recordOrBlock(cc, name, denialCode, msg, shadow)
	case webhook.ActionOverride:
		if shadow {
			cc.Guardrail.AddShadow(name)
			return nil
		}
		if isPre && len(verdict.OverrideArguments) > 0 {
			if err := cc.SetArgs(verdict.OverrideArguments); err != nil {
				return recordOrBlock(cc, name, denialCode, "webhook override_arguments invalid: "+err.Error(), false)
			}
			cc.Guardrail.AddMasked(name)
			return nil
		}
		if !isPre && len(verdict.OverrideResult) > 0 {
			if err := contentpolicy.Result(verdict.OverrideResult, 0); err != nil {
				return recordOrBlock(cc, name, denialCode, "webhook override_result invalid", false)
			}
			cc.SetResult(verdict.OverrideResult)
			cc.Guardrail.AddMasked(name)
			return nil
		}
		return nil
	default:
		return recordOrBlock(cc, name, denialCode, "unexpected webhook action", shadow)
	}
}

func (s *MCPFirewallScanner) runFutureAGICheck(
	ctx context.Context,
	cc *mcp.CallContext,
	isPre bool,
	name, denialCode string,
	cfg map[string]interface{},
	fg *futureagi.FutureAGIGuardrail,
	shadow bool,
) *mcp.Denial {
	var b strings.Builder
	b.WriteString("MCP tool: ")
	b.WriteString(cc.Tool.ExposedName)
	if cc.Upstream.ServerID != "" {
		b.WriteString(" (server: ")
		b.WriteString(cc.Upstream.ServerID)
		b.WriteByte(')')
	}
	if cond := customConditionText(cfg); cond != "" {
		b.WriteString("\nCondition: ")
		b.WriteString(cond)
	}
	if isPre {
		b.WriteString("\nArguments: ")
		b.WriteString(boundedString(string(cc.Args), maxScanTextBytes/2))
	} else {
		b.WriteString("\nResult: ")
		b.WriteString(boundedString(extractStringsFromJSON(cc.Result, maxScanTextBytes/2), maxScanTextBytes/2))
	}
	inp := singleTextCheckInput(b.String())
	inp.Metadata = map[string]string{
		"org_id":      cc.Principal.OrgID,
		"auth_key_id": cc.Principal.KeyID,
	}
	res := fg.Check(ctx, inp)
	if res != nil && (res.Err != nil || !res.Pass) {
		msg := res.Message
		if msg == "" {
			msg = fmt.Sprintf("custom condition %q blocked call", name)
		}
		return recordOrBlock(cc, name, denialCode, msg, shadow)
	}
	return nil
}

func customConditionText(cfg map[string]interface{}) string {
	for _, k := range []string{"condition", "rule", "prompt", "criteria"} {
		if v, ok := cfg[k].(string); ok && strings.TrimSpace(v) != "" {
			return strings.TrimSpace(v)
		}
	}
	return ""
}

func (s *MCPFirewallScanner) piiGuardrail(mode string, orgCheck *tenant.GuardrailCheck) *pii.PIIGuardrail {
	if orgCheck != nil && len(orgCheck.Config) > 0 {
		merged := make(map[string]interface{}, len(orgCheck.Config)+1)
		for k, v := range orgCheck.Config {
			merged[k] = v
		}
		merged["remediation"] = mode
		return pii.New(merged)
	}
	switch mode {
	case "mask":
		return s.defaultPIIMask
	case "redact":
		return s.defaultPIIRedact
	case "hash":
		return s.defaultPIIHash
	default:
		return s.defaultPIIBlock
	}
}

func (s *MCPFirewallScanner) secretsGuardrail(mode string, orgCheck *tenant.GuardrailCheck) *secrets.SecretsGuardrail {
	if orgCheck != nil && len(orgCheck.Config) > 0 {
		merged := make(map[string]interface{}, len(orgCheck.Config)+1)
		for k, v := range orgCheck.Config {
			merged[k] = v
		}
		merged["remediation"] = mode
		return secrets.New(merged)
	}
	if mode == "redact" {
		return s.defaultSecretsRedact
	}
	return s.defaultSecretsBlock
}

func resolvePIIMode(lower string, orgCheck *tenant.GuardrailCheck) string {
	if _, suffix, ok := strings.Cut(lower, ":"); ok {
		switch suffix {
		case "mask", "redact", "hash", "block":
			return suffix
		}
	}
	if orgCheck != nil {
		if v, ok := orgCheck.Config["remediation"].(string); ok {
			switch strings.ToLower(strings.TrimSpace(v)) {
			case "mask", "redact", "hash", "block":
				return strings.ToLower(strings.TrimSpace(v))
			}
		}
		switch strings.ToLower(strings.TrimSpace(orgCheck.Action)) {
		case "mask":
			return "mask"
		case "redact":
			return "redact"
		case "hash":
			return "hash"
		}
	}
	return "block"
}

func resolveSecretsMode(lower string, orgCheck *tenant.GuardrailCheck) string {
	if _, suffix, ok := strings.Cut(lower, ":"); ok {
		switch suffix {
		case "redact", "mask":
			return "redact"
		case "block":
			return "block"
		}
	}
	if orgCheck != nil {
		if v, ok := orgCheck.Config["remediation"].(string); ok {
			switch strings.ToLower(strings.TrimSpace(v)) {
			case "redact", "mask":
				return "redact"
			case "block":
				return "block"
			}
		}
		switch strings.ToLower(strings.TrimSpace(orgCheck.Action)) {
		case "mask", "redact":
			return "redact"
		}
	}
	return "block"
}

func lookupOrgGuardrailCheck(cfg *tenant.OrgConfig, name string) *tenant.GuardrailCheck {
	if cfg == nil || cfg.Guardrails == nil || len(cfg.Guardrails.Checks) == 0 {
		return nil
	}
	if c, ok := cfg.Guardrails.Checks[name]; ok {
		return c
	}
	return nil
}

func recordOrBlock(cc *mcp.CallContext, checkName, denialCode, reason string, shadow bool) *mcp.Denial {
	if shadow {
		cc.Guardrail.AddShadow(checkName)
		slog.Info("mcp firewall check matched in shadow mode",
			"check", checkName,
			"tool", cc.Tool.ExposedName,
			"server", cc.Upstream.ServerID,
			"org_id", cc.Principal.OrgID,
		)
		return nil
	}
	cc.Guardrail.AddBlocked(checkName)
	slog.Warn("mcp firewall blocked call",
		"check", checkName,
		"code", denialCode,
		"tool", cc.Tool.ExposedName,
		"server", cc.Upstream.ServerID,
		"org_id", cc.Principal.OrgID,
	)
	return &mcp.Denial{
		Type:    models.ErrTypeInvalidRequest,
		Code:    denialCode,
		Message: "guardrail: " + reason,
		RPCCode: mcp.ErrCodeInvalidRequest,
	}
}

func payloadBytes(cc *mcp.CallContext, isPre bool) json.RawMessage {
	if isPre {
		return cc.Args
	}
	return cc.Result
}

func applyRewrittenPayload(cc *mcp.CallContext, isPre bool, rewritten json.RawMessage) error {
	if isPre {
		return cc.SetArgs(rewritten)
	}
	cc.SetResult(rewritten)
	return nil
}

func singleTextCheckInput(text string) *guardrails.CheckInput {
	raw, _ := json.Marshal(text)
	return &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{
			Model: "mcp-firewall",
			Messages: []models.Message{
				{Role: "user", Content: raw},
			},
		},
	}
}

func extractSingleText(inp *guardrails.CheckInput) string {
	if inp == nil || inp.Request == nil || len(inp.Request.Messages) == 0 {
		return ""
	}
	var s string
	if json.Unmarshal(inp.Request.Messages[0].Content, &s) == nil {
		return s
	}
	return string(inp.Request.Messages[0].Content)
}

func collectToolDescriptionText(t mcp.Tool) string {
	var parts []string
	if strings.TrimSpace(t.Title) != "" {
		parts = append(parts, t.Title)
	}
	if strings.TrimSpace(t.Description) != "" {
		parts = append(parts, t.Description)
	}
	if len(t.InputSchema) > 0 {
		var schema any
		if json.Unmarshal(t.InputSchema, &schema) == nil {
			collectSchemaDescriptions(schema, &parts, 0)
		}
	}
	return boundedString(strings.Join(parts, "\n"), maxScanTextBytes)
}

func collectSchemaDescriptions(v any, out *[]string, depth int) {
	if depth > 16 || len(*out) > 256 {
		return
	}
	switch x := v.(type) {
	case map[string]any:
		for k, val := range x {
			if (k == "description" || k == "title") && val != nil {
				if s, ok := val.(string); ok && strings.TrimSpace(s) != "" {
					*out = append(*out, s)
				}
			} else {
				collectSchemaDescriptions(val, out, depth+1)
			}
		}
	case []any:
		for _, item := range x {
			collectSchemaDescriptions(item, out, depth+1)
		}
	}
}

func extractStringsFromJSON(raw json.RawMessage, limit int) string {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 {
		return ""
	}
	strs, err := protocol.Strings(trimmed)
	if err != nil {
		return boundedString(string(trimmed), limit)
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

func boundedString(s string, maxBytes int) string {
	if maxBytes <= 0 || len(s) <= maxBytes {
		return s
	}
	return s[:maxBytes]
}

func decodeArgsMap(raw json.RawMessage) map[string]interface{} {
	if len(bytes.TrimSpace(raw)) == 0 {
		return nil
	}
	var m map[string]interface{}
	_ = json.Unmarshal(raw, &m)
	return m
}

func buildResultForMCPSec(raw json.RawMessage) *mcp.ToolCallResult {
	strs, err := protocol.Strings(raw)
	if err != nil {
		return &mcp.ToolCallResult{
			Content: []mcp.ContentPart{{Type: "text", Text: string(raw)}},
			Raw:     raw,
		}
	}
	parts := make([]mcp.ContentPart, len(strs))
	for i, s := range strs {
		parts[i] = mcp.ContentPart{Type: "text", Text: s}
	}
	return &mcp.ToolCallResult{Content: parts, Raw: raw}
}

var structuralMCPContentTypes = map[string]bool{
	"text": true, "image": true, "audio": true, "resource": true, "resource_link": true,
}

// rewriteJSONStrings walks every string value in raw JSON (preserving numbers
// and skipping structural MCP enum fields and io.futureagi/* _meta entries) and
// applies fn. Returns the original raw slice untouched if no string changed.
func rewriteJSONStrings(raw json.RawMessage, fn func(string) (string, bool)) (json.RawMessage, bool, error) {
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var root any
	if err := dec.Decode(&root); err != nil {
		return raw, false, err
	}
	changed := false
	updated := walkRewrite(root, "", false, fn, &changed, 0)
	if !changed {
		return raw, false, nil
	}
	out, err := json.Marshal(updated)
	if err != nil {
		return raw, false, err
	}
	return out, true, nil
}

func walkRewrite(v any, key string, inMeta bool, fn func(string) (string, bool), changed *bool, depth int) any {
	if depth > 64 {
		return v
	}
	switch x := v.(type) {
	case string:
		if key == "type" && structuralMCPContentTypes[x] {
			return x
		}
		if key == "mimeType" || key == "role" {
			return x
		}
		if inMeta && strings.HasPrefix(key, protocol.GatewayMetaPrefix) {
			return x
		}
		if next, ok := fn(x); ok {
			*changed = true
			return next
		}
		return x
	case map[string]any:
		isMetaObj := inMeta || key == "_meta"
		for k, val := range x {
			if isMetaObj && strings.HasPrefix(k, protocol.GatewayMetaPrefix) {
				continue
			}
			x[k] = walkRewrite(val, k, isMetaObj, fn, changed, depth+1)
		}
		return x
	case []any:
		for i, item := range x {
			x[i] = walkRewrite(item, "", inMeta, fn, changed, depth+1)
		}
		return x
	default:
		return v
	}
}
