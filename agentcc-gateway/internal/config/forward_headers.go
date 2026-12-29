package config

import "strings"

// refusedForwardHeaders may never be forwarded to an MCP upstream: inbound
// credentials and the MCP session and version headers, which
// belong to the gateway's own hop.
var refusedForwardHeaders = map[string]bool{
	"authorization":        true,
	"cookie":               true,
	"x-api-key":            true,
	"proxy-authorization":  true,
	"mcp-session-id":       true,
	"mcp-protocol-version": true,
}

// ForwardHeaderRefused reports whether an MCP server may never forward the
// inbound header name upstream: the refused list above, and every x-agentcc-*
// and x-omega-* header. Names match case-insensitively. The org-config check
// applies the same rule.
func ForwardHeaderRefused(name string) bool {
	n := strings.ToLower(strings.TrimSpace(name))
	return refusedForwardHeaders[n] || strings.HasPrefix(n, "x-agentcc-") || strings.HasPrefix(n, "x-omega-")
}
