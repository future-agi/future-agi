// Package mcpsec implements a guardrail that enforces MCP (Model Context Protocol)
// security policies. It validates MCP tool calls against server allowlists,
// blocks specific tools, validates inputs for injection patterns, and enforces
// rate limits on MCP tool calls per request.
package mcpsec

import (
	"context"
	"fmt"
	"log/slog"
	"regexp"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Common injection patterns to detect in MCP tool arguments.
var injectionPatterns = []*regexp.Regexp{
	regexp.MustCompile(`(?i)\bexec\s*\(`),
	regexp.MustCompile(`(?i)\beval\s*\(`),
	regexp.MustCompile(`(?i)\bsystem\s*\(`),
	regexp.MustCompile(`;\s*rm\s+`),
	regexp.MustCompile(`\|\s*sh\b`),
	regexp.MustCompile(`(?i)\bdrop\s+table\b`),
	regexp.MustCompile(`(?i)\bdelete\s+from\b`),
	regexp.MustCompile(`(?i)<script[^>]*>`),
}

// toolRateCounter tracks per-tool call counts in time buckets for rate limiting.
type toolRateCounter struct {
	count  atomic.Int64
	bucket atomic.Int64 // unix minute
}

// MCPSecGuardrail enforces MCP security policies.
type MCPSecGuardrail struct {
	name               string
	allowedServers     []string
	blockedTools       []string
	validateInputs     bool
	validateOutputs    bool
	maxCallsPerRequest int
	customPatterns     []*regexp.Regexp
	invalidPatterns    bool           // custom_patterns has an entry that cannot be checked
	toolRateLimits     map[string]int // tool name → max calls per minute
	toolRateCounters   sync.Map       // tool name → *toolRateCounter
}

// New creates a MCPSecGuardrail from config.
func New(name string, cfg map[string]interface{}) *MCPSecGuardrail {
	g := &MCPSecGuardrail{
		name:               name,
		validateInputs:     true,
		validateOutputs:    true,
		maxCallsPerRequest: 10,
	}

	// Parse allowed_servers from comma-separated string or string slice.
	g.allowedServers = parseStringList(cfg, "allowed_servers")
	g.blockedTools = parseStringList(cfg, "blocked_tools")

	if v, ok := cfg["validate_inputs"]; ok {
		switch b := v.(type) {
		case bool:
			g.validateInputs = b
		case string:
			g.validateInputs = b == "true"
		}
	}
	if v, ok := cfg["validate_outputs"]; ok {
		switch b := v.(type) {
		case bool:
			g.validateOutputs = b
		case string:
			g.validateOutputs = b == "true"
		}
	}
	if v, ok := cfg["max_calls_per_request"]; ok {
		switch n := v.(type) {
		case float64:
			g.maxCallsPerRequest = int(n)
		case int:
			g.maxCallsPerRequest = n
		}
	}

	// Parse custom injection patterns. Tool calls that an invalid one applies to
	// fail the check, which still names what the valid ones match.
	patterns, readable := customPatternList(cfg)
	for _, raw := range patterns {
		re, err := regexp.Compile(raw)
		if err != nil {
			slog.Error("mcpsec: invalid custom pattern, tool calls fail the check while validation is on", "guardrail", name, "pattern", raw, "error", err)
			g.invalidPatterns = true
			continue
		}
		g.customPatterns = append(g.customPatterns, re)
	}
	if !readable {
		slog.Error("mcpsec: custom_patterns must be strings, tool calls fail the check while validation is on", "guardrail", name)
		g.invalidPatterns = true
	}

	// Parse per-tool rate limits (map of tool name → max calls/min).
	if v, ok := cfg["tool_rate_limits"]; ok {
		if m, ok := v.(map[string]interface{}); ok {
			g.toolRateLimits = make(map[string]int, len(m))
			for tool, limit := range m {
				switch n := limit.(type) {
				case float64:
					g.toolRateLimits[tool] = int(n)
				case int:
					g.toolRateLimits[tool] = n
				}
			}
		}
	}

	return g
}

func (g *MCPSecGuardrail) Name() string            { return g.name }
func (g *MCPSecGuardrail) Stage() guardrails.Stage { return guardrails.StagePre }

// ChecksRequestOnly marks that Check never reads the InspectionRequest.
func (g *MCPSecGuardrail) ChecksRequestOnly() {}

// ComputesOnly marks that Check only computes.
func (g *MCPSecGuardrail) ComputesOnly() bool { return true }

// IsMCPSecConfig returns true if the config specifies an MCP security guardrail.
func IsMCPSecConfig(cfg map[string]interface{}) bool {
	if cfg == nil {
		return false
	}
	provider, _ := cfg["provider"].(string)
	return provider == "mcp_security"
}

// Check evaluates MCP tool calls against security policies.
func (g *MCPSecGuardrail) Check(ctx context.Context, input *guardrails.CheckInput) *guardrails.CheckResult {
	if input == nil {
		return &guardrails.CheckResult{Pass: true}
	}

	var violations []string

	// Check request tools and tool calls.
	if input.Request != nil {
		// Check tool definitions in the request.
		var reader models.ToolReader
		offered, readable := reader.Offered(input.Request)
		if !readable && len(g.blockedTools) > 0 {
			violations = append(violations, fmt.Sprintf("the functions this request offers cannot be read: each needs a name, and all of them can have up to %d members", models.MaxToolsMembers))
		}
		for _, tool := range offered {
			if len(g.blockedTools) == 0 {
				break
			}
			readings, clear := reader.Read(tool)
			if !clear {
				violations = append(violations, fmt.Sprintf("a tool that this request offers cannot be read: it has a member twice, or more than %d, or all tools have more than %d", models.MaxToolMembers, models.MaxToolsMembers))
				break
			}
			var names []string
			for _, read := range readings {
				for _, name := range []string{read.OwnName(), read.Function.Name} {
					if !slices.Contains(names, name) {
						names = append(names, name)
					}
				}
			}
			for _, name := range names {
				if g.isBlockedTool(name) {
					violations = append(violations, fmt.Sprintf("blocked tool: %s", name))
				}
			}
		}

		// Check tool calls in messages (for multi-turn with tool results).
		callCount := 0
		for _, msg := range input.Request.Messages {
			for _, call := range msg.FunctionCalls() {
				callCount++
				if g.isBlockedTool(call.Name) {
					violations = append(violations, fmt.Sprintf("blocked tool call: %s", call.Name))
				}
				if g.validateInputs && containsInjection(call.Arguments) {
					violations = append(violations, fmt.Sprintf("injection detected in tool args: %s", call.Name))
				}
				if g.validateInputs && g.containsCustomInjection(call.Arguments) {
					violations = append(violations, fmt.Sprintf("custom injection pattern in tool args: %s", call.Name))
				}
				if g.validateInputs && g.invalidPatterns {
					violations = append(violations, fmt.Sprintf("custom_patterns has an invalid entry, so tool args cannot be checked: %s", call.Name))
				}
				if !g.checkToolRateLimit(call.Name) {
					violations = append(violations, fmt.Sprintf("rate limit exceeded for tool: %s", call.Name))
				}
			}
		}

		// Check max calls per request.
		if g.maxCallsPerRequest > 0 && callCount > g.maxCallsPerRequest {
			violations = append(violations, fmt.Sprintf("too many tool calls: %d > %d", callCount, g.maxCallsPerRequest))
		}
	}

	// Check response tool calls.
	if input.Response != nil {
		for _, choice := range input.Response.Choices {
			for _, call := range choice.Message.FunctionCalls() {
				if strings.TrimSpace(call.Name) == "" && call.Arguments != "" && len(g.blockedTools) > 0 {
					violations = append(violations, "the calls this answer makes cannot be read: each needs a name")
				}
				if g.isBlockedTool(call.Name) {
					violations = append(violations, fmt.Sprintf("blocked response tool call: %s", call.Name))
				}
				if g.validateOutputs && containsInjection(call.Arguments) {
					violations = append(violations, fmt.Sprintf("injection in response tool args: %s", call.Name))
				}
				if g.validateOutputs && g.containsCustomInjection(call.Arguments) {
					violations = append(violations, fmt.Sprintf("custom injection in response tool args: %s", call.Name))
				}
				if g.validateOutputs && g.invalidPatterns {
					violations = append(violations, fmt.Sprintf("custom_patterns has an invalid entry, so response tool args cannot be checked: %s", call.Name))
				}
			}
		}
	}

	if len(violations) == 0 {
		return &guardrails.CheckResult{Pass: true, Score: 0.0, Message: "MCP security check passed"}
	}

	return &guardrails.CheckResult{
		Pass:    false,
		Score:   1.0,
		Message: fmt.Sprintf("MCP security violations: %s", strings.Join(violations, "; ")),
		Details: map[string]interface{}{
			"violations": violations,
		},
	}
}

// isBlockedTool checks if a tool name is in the blocked list.
func (g *MCPSecGuardrail) isBlockedTool(name string) bool {
	for _, blocked := range g.blockedTools {
		if blocked == name {
			return true
		}
	}
	return false
}

// containsInjection checks if a string contains built-in injection patterns.
func containsInjection(s string) bool {
	for _, pattern := range injectionPatterns {
		if pattern.MatchString(s) {
			return true
		}
	}
	return false
}

// containsCustomInjection checks custom user-defined patterns.
func (g *MCPSecGuardrail) containsCustomInjection(s string) bool {
	for _, pattern := range g.customPatterns {
		if pattern.MatchString(s) {
			return true
		}
	}
	return false
}

// checkToolRateLimit checks if a tool has exceeded its per-minute rate limit.
// Returns true if the call should be allowed.
func (g *MCPSecGuardrail) checkToolRateLimit(toolName string) bool {
	if g.toolRateLimits == nil {
		return true
	}
	limit, ok := g.toolRateLimits[toolName]
	if !ok || limit <= 0 {
		return true
	}

	currentMinute := time.Now().Unix() / 60

	val, _ := g.toolRateCounters.LoadOrStore(toolName, &toolRateCounter{})
	counter := val.(*toolRateCounter)

	// If we've moved to a new minute, reset the counter.
	if counter.bucket.Load() != currentMinute {
		counter.count.Store(1)
		counter.bucket.Store(currentMinute)
		return true
	}

	newCount := counter.count.Add(1)
	return newCount <= int64(limit)
}

// customPatternList returns the entries of custom_patterns without the empty
// ones, and whether each entry could be read: the setting is not set, a
// comma-separated string, or a list with only strings in it.
func customPatternList(cfg map[string]interface{}) (patterns []string, readable bool) {
	const key = "custom_patterns"
	switch list := cfg[key].(type) {
	case nil, string:
		return parseStringList(cfg, key), true
	case []string:
		for _, s := range list {
			if s != "" {
				patterns = append(patterns, s)
			}
		}
		return patterns, true
	case []interface{}:
		readable = true
		for _, item := range list {
			s, ok := item.(string)
			if !ok {
				readable = false
			}
			if s != "" {
				patterns = append(patterns, s)
			}
		}
		return patterns, readable
	default:
		return nil, false
	}
}

// parseStringList extracts a string list from config (comma-separated string or string slice).
func parseStringList(cfg map[string]interface{}, key string) []string {
	if v, ok := cfg[key].(string); ok && v != "" {
		var result []string
		for _, p := range strings.Split(v, ",") {
			if t := strings.TrimSpace(p); t != "" {
				result = append(result, t)
			}
		}
		return result
	}
	if arr, ok := cfg[key].([]interface{}); ok {
		var result []string
		for _, item := range arr {
			if s, ok := item.(string); ok && s != "" {
				result = append(result, s)
			}
		}
		return result
	}
	return nil
}
