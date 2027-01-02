package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"slices"
	"strings"
	"sync/atomic"
	"unicode/utf8"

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
	// metaKeyScanWarning is placed in a tool's _meta when tools/list scanning
	// flags a suspicious description in warn or shadow mode.
	metaKeyScanWarning = protocol.GatewayMetaPrefix + "scan_warning"

	// Overlapping chunk sizing for full-payload inspection up to 8 MiB
	// (matching contentpolicy's max payload limit). Anything beyond
	// maxTotalScanBytes fails closed in enforcing mode rather than silently
	// truncating.
	scanChunkBytes    = 256 << 10
	scanChunkOverlap  = 4 << 10
	maxTotalScanBytes = 8 << 20

	maxJSONRewriteDepth = 128
	maxSchemaWalkDepth  = 32
	maxSchemaBytes      = 256 << 10
)

var errJSONDepthExceeded = errors.New("JSON nesting depth exceeds scanner limit")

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

// ScanList scans tools/list descriptions, titles, inputSchema, and outputSchema
// (including object-valued description/title properties, enum values, and
// default strings) for prompt injection according to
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
		text, truncated := collectToolDescriptionText(tool)
		if text == "" && !truncated {
			out = append(out, tool)
			continue
		}
		var flagged *guardrails.CheckResult
		if truncated {
			flagged = &guardrails.CheckResult{
				Pass:    false,
				Score:   1.0,
				Message: "tool metadata exceeds scanner inspection limit",
			}
		} else {
			for _, chunk := range splitWithOverlap(text, scanChunkBytes, scanChunkOverlap) {
				res := s.defaultInjection.Check(ctx, singleTextCheckInput(chunk))
				if res != nil && (res.Err != nil || !res.Pass) {
					flagged = res
					break
				}
			}
		}
		if flagged == nil {
			out = append(out, tool)
			continue
		}
		if cfg.Descriptions == "block" && !cfg.Shadow {
			slog.Warn("mcp tool description blocked by injection scan",
				"tool", tool.Name,
				"org_id", cc.Principal.OrgID,
				"score", flagged.Score,
			)
			continue
		}
		warnPayload, err := json.Marshal(map[string]any{
			"check":   "prompt-injection",
			"score":   flagged.Score,
			"message": flagged.Message,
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
		orgCheck, exactDisabled := lookupOrgGuardrailCheck(cc.OrgConfig, name)
		if exactDisabled {
			cc.Guardrail.AddChecked("skipped:" + name)
			cc.SetEvidence("scan_skipped_"+name, map[string]any{
				"check":  name,
				"reason": "disabled_in_org_guardrails",
			})
			continue
		}
		if d := s.runSingleCheck(cc, isPre, eventName, denialCode, name, orgCheck, shadow); d != nil {
			return d
		}
	}
	return nil
}

func isPIICheckToken(lower string) bool {
	return lower == "pii" || lower == "pii-detection" ||
		strings.HasPrefix(lower, "pii:") || strings.HasPrefix(lower, "pii-detection:")
}

func isSecretsCheckToken(lower string) bool {
	return lower == "secrets" || lower == "secret-detection" ||
		strings.HasPrefix(lower, "secrets:") || strings.HasPrefix(lower, "secret-detection:")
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

	// 2. Prompt injection check (overlapping chunk scan up to 8 MiB, fail-closed past limit).
	if lower == "prompt-injection" || lower == "injection" {
		cc.Guardrail.AddChecked(name)
		inj := s.defaultInjection
		if orgCheck != nil && len(orgCheck.Config) > 0 {
			inj = injection.New(orgCheck.Config)
		}
		return s.runChunkedCheck(ctx, cc, isPre, name, denialCode, "prompt injection detected", inj, shadow)
	}

	// 3. PII check (block OR inline mask/redact/hash). Accepts pii[:mode] and pii-detection[:mode].
	if isPIICheckToken(lower) {
		cc.Guardrail.AddChecked(name)
		mode, ok := resolvePIIMode(lower, orgCheck)
		if !ok {
			return recordOrBlock(cc, "unknown_check", denialCode, fmt.Sprintf("unsupported PII remediation mode in %q", name), shadow)
		}
		g := s.piiGuardrail(mode, orgCheck)
		return s.runPIICheck(ctx, cc, isPre, name, denialCode, mode, g, shadow)
	}

	// 4. Secrets check (block OR inline redact). Accepts secrets[:mode] and secret-detection[:mode].
	if isSecretsCheckToken(lower) {
		cc.Guardrail.AddChecked(name)
		mode, ok := resolveSecretsMode(lower, orgCheck)
		if !ok {
			return recordOrBlock(cc, "unknown_check", denialCode, fmt.Sprintf("unsupported secrets remediation mode in %q", name), shadow)
		}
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
				return s.runChunkedCheck(ctx, cc, isPre, name, denialCode, fmt.Sprintf("guardrail %q blocked payload", name), g, shadow)
			}
		}
	}

	// Fail closed on unknown / unconfigured check names using a neutral check
	// tag ("unknown_check") so typos never falsely trigger content-based taint.
	cc.Guardrail.AddChecked("unknown_check")
	return recordOrBlock(cc, "unknown_check", denialCode, fmt.Sprintf("unknown MCP scan check %q", name), shadow)
}

func (s *MCPFirewallScanner) runChunkedCheck(
	ctx context.Context,
	cc *mcp.CallContext,
	isPre bool,
	name, denialCode, defaultMsg string,
	g guardrails.Guardrail,
	shadow bool,
) *mcp.Denial {
	chunks, exceeded := extractStringChunksFromJSON(payloadBytes(cc, isPre), scanChunkBytes, scanChunkOverlap, maxTotalScanBytes)
	if exceeded && !shadow {
		return recordOrBlock(cc, name, denialCode, "payload exceeds scanner inspection limit", false)
	}
	for _, chunk := range chunks {
		if chunk == "" {
			continue
		}
		res := g.Check(ctx, singleTextCheckInput(chunk))
		if res != nil && (res.Err != nil || !res.Pass) {
			msg := res.Message
			if msg == "" {
				msg = defaultMsg
			}
			return recordOrBlock(cc, name, denialCode, msg, shadow)
		}
	}
	if exceeded {
		return recordOrBlock(cc, name, denialCode, "payload exceeds scanner inspection limit", shadow)
	}
	return nil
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
		return s.runChunkedCheck(ctx, cc, isPre, name, denialCode, "PII detected in MCP payload", g, shadow)
	}

	var detected bool
	var checkErr error
	rewritten, changed, err := rewriteJSONStrings(raw, isPre, func(text string) (string, bool) {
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
		return recordOrBlock(cc, name, denialCode, "PII payload rewrite failed: "+err.Error(), shadow)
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
		return s.runChunkedCheck(ctx, cc, isPre, name, denialCode, "secret detected in MCP payload", g, shadow)
	}

	var detected bool
	var checkErr error
	rewritten, changed, err := rewriteJSONStrings(raw, isPre, func(text string) (string, bool) {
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
		return recordOrBlock(cc, name, denialCode, "secret payload rewrite failed: "+err.Error(), shadow)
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
		Event:     eventName,
		Tool:      cc.Tool.ExposedName,
		ServerID:  cc.Upstream.ServerID,
		Arguments: cc.Args,
		Metadata: map[string]string{
			"org_id":         cc.Principal.OrgID,
			"auth_key_id":    cc.Principal.KeyID,
			"agent_id":       cc.Agent.AgentID,
			"run_id":         cc.Agent.RunID,
			"virtual_server": cc.VirtualServer,
		},
	}
	if !isPre {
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
		if isPre {
			// Refuse wrong-phase override (override_result during before_execute or missing override_arguments).
			if len(verdict.OverrideResult) > 0 || len(verdict.OverrideArguments) == 0 {
				return recordOrBlock(cc, name, denialCode, "webhook override for before_execute must supply only override_arguments", shadow)
			}
			if shadow {
				cc.Guardrail.AddShadow(name)
				return nil
			}
			if err := cc.SetArgs(verdict.OverrideArguments); err != nil {
				return recordOrBlock(cc, name, denialCode, "webhook override_arguments invalid: "+err.Error(), false)
			}
			cc.Guardrail.AddMasked(name)
			return nil
		}
		// Refuse wrong-phase override (override_arguments during after_execute or missing override_result).
		if len(verdict.OverrideArguments) > 0 || len(verdict.OverrideResult) == 0 {
			return recordOrBlock(cc, name, denialCode, "webhook override for after_execute must supply only override_result", shadow)
		}
		if shadow {
			cc.Guardrail.AddShadow(name)
			return nil
		}
		if err := contentpolicy.Result(verdict.OverrideResult, 0); err != nil {
			return recordOrBlock(cc, name, denialCode, "webhook override_result invalid", false)
		}
		cc.SetResult(verdict.OverrideResult)
		cc.Guardrail.AddMasked(name)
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
	chunks, exceeded := extractStringChunksFromJSON(payloadBytes(cc, isPre), scanChunkBytes, scanChunkOverlap, maxTotalScanBytes)
	if len(chunks) == 0 {
		chunks = []string{""}
	}
	cond := customConditionText(cfg)
	for _, chunk := range chunks {
		var b strings.Builder
		b.WriteString("MCP tool: ")
		b.WriteString(cc.Tool.ExposedName)
		if cc.Upstream.ServerID != "" {
			b.WriteString(" (server: ")
			b.WriteString(cc.Upstream.ServerID)
			b.WriteByte(')')
		}
		if cond != "" {
			b.WriteString("\nCondition: ")
			b.WriteString(cond)
		}
		if isPre {
			b.WriteString("\nArguments: ")
			b.WriteString(chunk)
		} else {
			b.WriteString("\nResult: ")
			b.WriteString(chunk)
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
	}
	if exceeded {
		return recordOrBlock(cc, name, denialCode, "payload exceeds scanner inspection limit", shadow)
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

func resolvePIIMode(lower string, orgCheck *tenant.GuardrailCheck) (string, bool) {
	if _, suffix, ok := strings.Cut(lower, ":"); ok {
		switch suffix {
		case "mask", "redact", "hash", "block":
			return suffix, true
		default:
			return "", false
		}
	}
	if orgCheck != nil {
		if v, ok := orgCheck.Config["remediation"].(string); ok {
			switch strings.ToLower(strings.TrimSpace(v)) {
			case "mask", "redact", "hash", "block":
				return strings.ToLower(strings.TrimSpace(v)), true
			}
		}
		switch strings.ToLower(strings.TrimSpace(orgCheck.Action)) {
		case "mask":
			return "mask", true
		case "redact":
			return "redact", true
		case "hash":
			return "hash", true
		}
	}
	return "block", true
}

func resolveSecretsMode(lower string, orgCheck *tenant.GuardrailCheck) (string, bool) {
	if _, suffix, ok := strings.Cut(lower, ":"); ok {
		switch suffix {
		case "redact", "mask":
			return "redact", true
		case "block":
			return "block", true
		default:
			return "", false
		}
	}
	if orgCheck != nil {
		if v, ok := orgCheck.Config["remediation"].(string); ok {
			switch strings.ToLower(strings.TrimSpace(v)) {
			case "redact", "mask":
				return "redact", true
			case "block":
				return "block", true
			}
		}
		switch strings.ToLower(strings.TrimSpace(orgCheck.Action)) {
		case "mask", "redact":
			return "redact", true
		}
	}
	return "block", true
}

// lookupOrgGuardrailCheck resolves an org-level guardrail check for MCP scan
// token name. exactDisabled is true ONLY when the org check matches name
// exactly (aligning with console UI exact-name warnings). Alias/base fallbacks
// for suffixed built-in tokens (e.g. pii:redact -> pii-detection) inherit
// custom config ONLY when the alias check is Enabled==true so a disabled chat
// guardrail never silently disables an explicit MCP scanner shield (P2-a).
func lookupOrgGuardrailCheck(cfg *tenant.OrgConfig, name string) (*tenant.GuardrailCheck, bool) {
	if cfg == nil || cfg.Guardrails == nil || len(cfg.Guardrails.Checks) == 0 {
		return nil, false
	}
	if c, ok := cfg.Guardrails.Checks[name]; ok && c != nil {
		return c, !c.Enabled
	}
	lower := strings.ToLower(strings.TrimSpace(name))
	for k, c := range cfg.Guardrails.Checks {
		if c != nil && strings.ToLower(strings.TrimSpace(k)) == lower {
			return c, !c.Enabled
		}
	}
	var aliases []string
	if base, _, hasColon := strings.Cut(lower, ":"); hasColon && base != "" {
		aliases = append(aliases, base)
	}
	if isPIICheckToken(lower) {
		aliases = append(aliases, "pii", "pii-detection")
	} else if isSecretsCheckToken(lower) {
		aliases = append(aliases, "secrets", "secret-detection")
	}
	for _, cand := range aliases {
		if c, ok := cfg.Guardrails.Checks[cand]; ok && c != nil && c.Enabled {
			return c, false
		}
	}
	for k, c := range cfg.Guardrails.Checks {
		if c == nil || !c.Enabled {
			continue
		}
		kl := strings.ToLower(strings.TrimSpace(k))
		for _, cand := range aliases {
			if kl == cand {
				return c, false
			}
		}
	}
	return nil, false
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

// collectToolDescriptionText extracts tool title, description, and schema text
// from BOTH inputSchema and outputSchema (recursing even into properties
// literally named "description" or "title", and capturing enum/default strings).
// jsonSchemaStructuralKeys lists boilerplate JSON Schema keywords whose key
// names carry no prompt payload; we skip emitting these key tokens while still
// recursing into their values so large multi-hundred-property tools stay well
// within maxSchemaBytes (P2-c).
var jsonSchemaStructuralKeys = map[string]struct{}{
	"$schema": {}, "$id": {}, "$defs": {}, "definitions": {},
	"type": {}, "properties": {}, "required": {}, "additionalProperties": {},
	"items": {}, "prefixItems": {}, "anyOf": {}, "oneOf": {}, "allOf": {}, "not": {},
	"format": {}, "minimum": {}, "maximum": {}, "minLength": {}, "maxLength": {},
	"minItems": {}, "maxItems": {}, "uniqueItems": {}, "nullable": {},
	"readOnly": {}, "writeOnly": {}, "deprecated": {},
}

func collectToolDescriptionText(t mcp.Tool) (string, bool) {
	var parts []string
	usedBytes := 0
	truncated := false
	addTop := func(str string) {
		if strings.TrimSpace(str) == "" {
			return
		}
		if usedBytes+len(str) > maxSchemaBytes {
			truncated = true
			return
		}
		parts = append(parts, str)
		usedBytes += len(str) + 1
	}
	addTop(t.Title)
	addTop(t.Description)
	for _, rawSchema := range []json.RawMessage{t.InputSchema, t.OutputSchema} {
		if len(bytes.TrimSpace(rawSchema)) == 0 {
			continue
		}
		var schema any
		if json.Unmarshal(rawSchema, &schema) == nil {
			collectSchemaMetadata(schema, &parts, &usedBytes, &truncated, 0)
		}
	}
	joined := strings.Join(parts, "\n")
	if len(joined) > maxSchemaBytes {
		return joined[:maxSchemaBytes], true
	}
	return joined, truncated
}

func collectSchemaMetadata(v any, out *[]string, usedBytes *int, truncated *bool, depth int) {
	if *truncated {
		return
	}
	if depth > maxSchemaWalkDepth {
		*truncated = true
		return
	}
	appendStr := func(str string) bool {
		if strings.TrimSpace(str) == "" {
			return true
		}
		if *usedBytes+len(str) > maxSchemaBytes {
			*truncated = true
			return false
		}
		*out = append(*out, str)
		*usedBytes += len(str) + 1
		return true
	}
	switch x := v.(type) {
	case string:
		appendStr(x)
	case map[string]any:
		keys := make([]string, 0, len(x))
		for k := range x {
			keys = append(keys, k)
		}
		slices.Sort(keys)
		for _, k := range keys {
			if _, structural := jsonSchemaStructuralKeys[k]; !structural {
				if !appendStr(k) {
					return
				}
			}
			if val := x[k]; val != nil {
				collectSchemaMetadata(val, out, usedBytes, truncated, depth+1)
				if *truncated {
					return
				}
			}
		}
	case []any:
		for _, item := range x {
			collectSchemaMetadata(item, out, usedBytes, truncated, depth+1)
			if *truncated {
				return
			}
		}
	}
}

// extractStringChunksFromJSON extracts all decoded JSON strings up to maxTotal
// bytes and splits them into overlapping scan windows so payloads past 512 KiB
// are scanned completely instead of silently truncated.
func extractStringChunksFromJSON(raw json.RawMessage, chunkSize, overlap, maxTotal int) ([]string, bool) {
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
	return splitWithOverlap(all, chunkSize, overlap), exceeded
}

func splitWithOverlap(s string, chunkSize, overlap int) []string {
	if chunkSize <= 0 || len(s) <= chunkSize {
		return []string{s}
	}
	if overlap >= chunkSize {
		overlap = chunkSize / 4
	}
	step := chunkSize - overlap
	var chunks []string
	for start := 0; start < len(s); start += step {
		end := start + chunkSize
		if end > len(s) {
			end = len(s)
		}
		// Keep valid UTF-8 boundaries.
		sStart := start
		for sStart > 0 && sStart < len(s) && !utf8.RuneStart(s[sStart]) {
			sStart--
		}
		sEnd := end
		for sEnd > sStart && sEnd < len(s) && !utf8.RuneStart(s[sEnd]) {
			sEnd--
		}
		if sEnd <= sStart {
			sEnd = end
		}
		chunks = append(chunks, s[sStart:sEnd])
		if end == len(s) {
			break
		}
	}
	return chunks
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

var structuralMCPRoles = map[string]bool{
	"user": true, "assistant": true, "system": true,
}

// rewriteJSONStrings walks every string value in raw JSON (preserving numbers
// and failing closed when nesting exceeds maxJSONRewriteDepth) and applies fn.
// Structural MCP envelope fields are skipped ONLY at their exact MCP result
// envelope positions (never inside tool arguments).
func rewriteJSONStrings(raw json.RawMessage, isPre bool, fn func(string) (string, bool)) (json.RawMessage, bool, error) {
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var root any
	if err := dec.Decode(&root); err != nil {
		return raw, false, err
	}
	changed := false
	updated, err := walkRewrite(root, isPre, nil, fn, &changed, 0)
	if err != nil {
		return raw, false, err
	}
	if !changed {
		return raw, false, nil
	}
	out, err := json.Marshal(updated)
	if err != nil {
		return raw, false, err
	}
	return out, true, nil
}

func isStructuralMCPResultField(path []string, val string) bool {
	// Top-level _meta["io.futureagi/*"] is gateway-owned metadata.
	if len(path) >= 2 && path[0] == "_meta" && strings.HasPrefix(path[1], protocol.GatewayMetaPrefix) {
		return true
	}
	// ToolCallResult: content[*].type / content[*].mimeType
	if len(path) == 3 && path[0] == "content" && path[1] == "[]" {
		if path[2] == "type" && structuralMCPContentTypes[val] {
			return true
		}
		if path[2] == "mimeType" {
			return true
		}
	}
	// ReadResourceResult: contents[*].mimeType
	if len(path) == 3 && path[0] == "contents" && path[1] == "[]" && path[2] == "mimeType" {
		return true
	}
	// GetPromptResult: messages[*].role / messages[*].content.type / messages[*].content.mimeType
	if len(path) == 3 && path[0] == "messages" && path[1] == "[]" && path[2] == "role" && structuralMCPRoles[val] {
		return true
	}
	if len(path) == 4 && path[0] == "messages" && path[1] == "[]" && path[2] == "content" {
		if path[3] == "type" && structuralMCPContentTypes[val] {
			return true
		}
		if path[3] == "mimeType" {
			return true
		}
	}
	return false
}

func walkRewrite(v any, isPre bool, path []string, fn func(string) (string, bool), changed *bool, depth int) (any, error) {
	if depth > maxJSONRewriteDepth {
		return nil, errJSONDepthExceeded
	}
	switch x := v.(type) {
	case string:
		if !isPre && isStructuralMCPResultField(path, x) {
			return x, nil
		}
		if next, ok := fn(x); ok {
			*changed = true
			return next, nil
		}
		return x, nil
	case map[string]any:
		for k, val := range x {
			childPath := append(path, k)
			if !isPre && len(childPath) == 2 && childPath[0] == "_meta" && strings.HasPrefix(k, protocol.GatewayMetaPrefix) {
				continue
			}
			nextVal, err := walkRewrite(val, isPre, childPath, fn, changed, depth+1)
			if err != nil {
				return nil, err
			}
			x[k] = nextVal
		}
		return x, nil
	case []any:
		childPath := append(path, "[]")
		for i, item := range x {
			nextItem, err := walkRewrite(item, isPre, childPath, fn, changed, depth+1)
			if err != nil {
				return nil, err
			}
			x[i] = nextItem
		}
		return x, nil
	default:
		return v, nil
	}
}
