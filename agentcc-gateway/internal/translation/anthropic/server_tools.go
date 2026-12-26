package anthropic

import (
	"bytes"
	"encoding/json"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/servertools"
)

// clientTools are the tools of r that go out as functions, and a drop for each one left
// out because Anthropic runs it itself: another provider's model would call it, and
// nobody would run the call. As in the translation from Gemini, the answer names it.
//
// Such a tool stays, as a function like the others, where the request makes no sense
// without it: it is the only one, tool_choice asks for it, or an earlier turn called it.
// https://platform.claude.com/docs/en/agents-and-tools/tool-use/tool-reference
func (r *MessagesRequest) clientTools() ([]AnthropicTool, []string) {
	var drops []string
	tools := slices.DeleteFunc(slices.Clone(r.Tools), func(t AnthropicTool) bool {
		drop := serverToolDrop(t.Type)
		if drop == "" || r.names(t.Name) {
			return false
		}
		if !slices.Contains(drops, drop) {
			drops = append(drops, drop)
		}
		return true
	})
	if len(tools) == 0 {
		return r.Tools, nil
	}
	return tools, drops
}

// serverToolDrop names a tool that Anthropic runs, "" for any other. A drop becomes an
// HTTP header, so it never repeats the request's own text.
func serverToolDrop(typ string) string {
	if tool, _, ok := servertools.ParseTool(typ); ok {
		return string(tool) + "_unsupported"
	}
	if typ == "mcp_toolset" || strings.HasPrefix(typ, "tool_search_tool_") || strings.HasPrefix(typ, "advisor_") {
		return "server_tool_unsupported"
	}
	return ""
}

// names reports whether tool_choice or a call in an earlier turn names this tool.
func (r *MessagesRequest) names(tool string) bool {
	var choice struct {
		Name string `json:"name"`
	}
	if json.Unmarshal(r.ToolChoice, &choice) == nil && choice.Name == tool {
		return true
	}
	return slices.ContainsFunc(r.Messages, func(m AnthropicMsg) bool {
		var blocks []ContentBlock
		return bytes.Contains(m.Content, []byte(`"tool_use"`)) && json.Unmarshal(m.Content, &blocks) == nil &&
			slices.ContainsFunc(blocks, func(b ContentBlock) bool { return b.Type == "tool_use" && b.Name == tool })
	})
}
