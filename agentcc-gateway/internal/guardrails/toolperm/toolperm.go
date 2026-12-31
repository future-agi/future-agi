// Package toolperm implements a guardrail that enforces tool/function call permissions.
// It validates tools in requests (pre-stage) and tool_calls in responses (post-stage)
// against configurable allow/deny lists with glob pattern matching.
package toolperm

import (
	"context"
	"fmt"
	"path/filepath"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// toolRef is one tool to decide about, and whether alias equivalence applies
// to it. An application function is matched by its exact name; two spellings
// of a function name are two different functions.
type toolRef struct {
	name    string
	builtin bool
	custom  bool // a custom tool: a pattern can also name them all, by their type
	// beside is a function's name in an entry of another type. It is the tool's own name in
	// one of type builtin_function.
	beside string
	own    bool
}

// matches reports whether a configured pattern covers this tool.
//
// For a provider-executed tool, every spelling of the same capability is
// tried: the patterns are globs, so canonicalizing the name alone would stop a
// pattern written the other way from matching — "*Execution" would miss
// code_execution. For a function the exact name is used, so an application
// function called "codeExecution" is not covered by a rule about the built-in
// code_execution, and the reverse.
func (g *ToolPermGuardrail) matches(tool toolRef) bool {
	if tool.beside != "" && (tool.own || g.mode == "denylist") && g.matchesAny(tool.beside) {
		return true
	}
	if !tool.builtin {
		return g.matchesAny(tool.name) || tool.custom && g.matchesAny(models.ToolTypeCustom)
	}
	for _, spelling := range models.CapabilitySpellings(tool.name) {
		if g.matchesAny(spelling) {
			return true
		}
	}
	return false
}

// ToolPermGuardrail enforces tool permission policies.
type ToolPermGuardrail struct {
	name     string
	mode     string // "allowlist", "denylist", "audit"
	patterns []string
	applyTo  string // "request", "response", "both"
}

// New creates a ToolPermGuardrail from config.
func New(name string, cfg map[string]interface{}) *ToolPermGuardrail {
	g := &ToolPermGuardrail{
		name:    name,
		mode:    "denylist",
		applyTo: "both",
	}

	if value, present := cfg["mode"]; present {
		// A missing mode defaults to denylist. An explicit malformed policy
		// must not silently become a different policy or permit all tools.
		if mode, ok := value.(string); ok {
			g.mode = mode
		} else {
			g.mode = ""
		}
	}
	if v, ok := cfg["apply_to"].(string); ok && v != "" {
		g.applyTo = v
	}

	// Parse tool patterns from comma-separated string or string slice.
	if v, ok := cfg["tools"].(string); ok && v != "" {
		for _, p := range strings.Split(v, ",") {
			if t := strings.TrimSpace(p); t != "" {
				g.patterns = append(g.patterns, t)
			}
		}
	} else if arr, ok := cfg["tools"].([]interface{}); ok {
		for _, item := range arr {
			if s, ok := item.(string); ok && s != "" {
				g.patterns = append(g.patterns, s)
			}
		}
	}

	return g
}

func (g *ToolPermGuardrail) Name() string            { return g.name }
func (g *ToolPermGuardrail) Stage() guardrails.Stage { return guardrails.StagePre }

// ChecksRequestOnly marks that Check never reads the InspectionRequest.
func (g *ToolPermGuardrail) ChecksRequestOnly() {}

// ComputesOnly marks that Check only computes.
func (g *ToolPermGuardrail) ComputesOnly() bool { return true }

// IsToolPermConfig returns true if the config specifies a tool permission guardrail.
func IsToolPermConfig(cfg map[string]interface{}) bool {
	if cfg == nil {
		return false
	}
	provider, _ := cfg["provider"].(string)
	return provider == "tool_permission"
}

// Check evaluates tool names against the permission policy.
func (g *ToolPermGuardrail) Check(ctx context.Context, input *guardrails.CheckInput) *guardrails.CheckResult {
	if g.mode != "allowlist" && g.mode != "denylist" && g.mode != "audit" {
		// This is a failing policy result, not an execution error that a
		// fail-open pipeline could ignore. Do not guess the original policy.
		return &guardrails.CheckResult{
			Pass:    false,
			Score:   1.0,
			Message: "invalid tool permission mode: restore allowlist, denylist or audit from the intended policy",
		}
	}
	if input == nil {
		return &guardrails.CheckResult{Pass: true}
	}

	var tools []toolRef

	// Collect tools from the request (pre-stage).
	if (g.applyTo == "request" || g.applyTo == "both") && input.Request != nil {
		var reader models.ToolReader
		offered, readable := reader.Offered(input.Request)
		if !readable && g.mode != "audit" {
			return &guardrails.CheckResult{
				Pass:    false,
				Score:   1.0,
				Message: fmt.Sprintf("tool permission cannot read the functions this request offers: each needs a name, and all of them can have up to %d members", models.MaxToolsMembers),
			}
		}
		// Each way in which a provider can read an entry: a list of allowed tools has to
		// allow all of them, and a list of denied ones denies any.
		for _, tool := range offered {
			readings, clear := reader.Read(tool)
			for _, tool := range readings {
				if g.mode != "audit" && (!clear || tool.Type == models.ToolTypeCustom && tool.ContradictsItsType()) {
					return &guardrails.CheckResult{
						Pass:    false,
						Score:   1.0,
						Message: fmt.Sprintf("tool permission cannot tell which tool an entry in tools means: it has two types or two names, a member twice, or more than %d members, or all entries have more than %d", models.MaxToolMembers, models.MaxToolsMembers),
					}
				}
				// The capability the provider will forward, not the function name
				// beside it. An entry naming one capability in its type and another
				// in its function passed a denylist for the first and was sent
				// anyway, and a bare {"google_search":{}} names no function at all.
				ref := toolRef{
					name:    tool.Capability(),
					builtin: tool.NamesBuiltinCapability(),
					custom:  tool.Type == models.ToolTypeCustom,
				}
				if !tool.IsFunction() {
					ref.beside, ref.own = tool.Function.Name, tool.Type == "builtin_function" && len(readings) == 1
				}
				tools = append(tools, ref)
			}
		}
	}

	// Collect tools from the response (post-stage). These are function calls
	// the model made, so they are matched by their exact names.
	if (g.applyTo == "response" || g.applyTo == "both") && input.Response != nil {
		names, readable := extractResponseToolNames(input.Response)
		if !readable && g.mode != "audit" {
			return &guardrails.CheckResult{
				Pass:    false,
				Score:   1.0,
				Message: "tool permission cannot read the calls this answer makes: each needs a name",
			}
		}
		for _, name := range names {
			tools = append(tools, toolRef{name: name})
		}
	}

	if len(tools) == 0 {
		return &guardrails.CheckResult{Pass: true}
	}

	toolNames := make([]string, 0, len(tools))
	for _, tool := range tools {
		toolNames = append(toolNames, tool.name)
	}

	var violations []string

	switch g.mode {
	case "allowlist":
		for _, tool := range tools {
			if !g.matches(tool) {
				violations = append(violations, tool.name)
			}
		}
	case "denylist":
		for _, tool := range tools {
			if g.matches(tool) {
				violations = append(violations, tool.name)
			}
		}
	case "audit":
		// In audit mode, flag matches but always pass.
		var matched []string
		for _, tool := range tools {
			if g.matches(tool) {
				matched = append(matched, tool.name)
			}
		}
		return &guardrails.CheckResult{
			Pass:    true,
			Score:   0.0,
			Message: fmt.Sprintf("audit: %d tools matched patterns", len(matched)),
			Details: map[string]interface{}{
				"matched_tools": matched,
				"all_tools":     toolNames,
				"mode":          "audit",
			},
		}
	}

	if len(violations) == 0 {
		return &guardrails.CheckResult{Pass: true, Score: 0.0, Message: "all tools permitted"}
	}

	return &guardrails.CheckResult{
		Pass:    false,
		Score:   1.0,
		Message: fmt.Sprintf("tool permission %s violation: %s", g.mode, strings.Join(violations, ", ")),
		Details: map[string]interface{}{
			"violations": violations,
			"mode":       g.mode,
		},
	}
}

// matchesAny checks if a tool name matches any of the configured patterns.
func (g *ToolPermGuardrail) matchesAny(name string) bool {
	for _, pattern := range g.patterns {
		if matched, _ := filepath.Match(pattern, name); matched {
			return true
		}
		// Also check exact match for simple strings.
		if pattern == name {
			return true
		}
	}
	return false
}

// extractResponseToolNames gets tool call names from response choices. readable
// is false when a call has no name.
func extractResponseToolNames(resp *models.ChatCompletionResponse) (names []string, readable bool) {
	if resp == nil {
		return nil, true
	}
	readable = true
	for _, choice := range resp.Choices {
		for _, call := range choice.Message.FunctionCalls() {
			if strings.TrimSpace(call.Name) == "" {
				readable = false
				continue
			}
			names = append(names, call.Name)
		}
	}
	return names, readable
}
