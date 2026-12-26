package anthropic

import (
	"bytes"
	"encoding/json"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/servertools"
)

// LeaveOutServerTools takes the tools that Anthropic runs itself out of req, which is the
// translation of body for another API, and names them, as the translation from Gemini
// does. The translation makes functions of the client of them: a model would call one,
// and nobody would run the call. A tool_choice that asks for one goes with it. One that an
// earlier turn has called stays: then the client runs it.
// https://platform.claude.com/docs/en/agents-and-tools/tool-use/tool-reference
func LeaveOutServerTools(body []byte, req *models.ChatCompletionRequest) (drops []string) {
	if !bytes.Contains(body, []byte(`"tools"`)) {
		return nil
	}
	var asked struct {
		Tools []struct {
			Type string `json:"type"`
			Name string `json:"name"`
		} `json:"tools"`
		ToolChoice struct {
			Name string `json:"name"`
		} `json:"tool_choice"`
	}
	if json.Unmarshal(body, &asked) != nil || len(asked.Tools) != len(req.Tools) {
		return nil
	}
	called := map[string]bool{} // read once: a request can have very many tools and calls
	for _, m := range req.Messages {
		for _, call := range m.ToolCalls {
			called[call.Function.Name] = true
		}
	}
	var kept []models.Tool
	for i, tool := range asked.Tools {
		run := runByAnthropic(tool.Type)
		if run == "" || called[tool.Name] {
			kept = append(kept, req.Tools[i])
			continue
		}
		if drop := run + "_unsupported"; !slices.Contains(drops, drop) {
			drops = append(drops, drop)
		}
		if tool.Name != "" && tool.Name == asked.ToolChoice.Name {
			req.ToolChoice = nil
		}
	}
	req.Tools = kept
	if len(kept) == 0 { // a provider refuses these without a tool
		req.ToolChoice, req.ParallelToolCalls = nil, nil
	}
	return drops
}

// runByAnthropic is the family of a tool that Anthropic runs, "" for any other. It goes
// into a header, so it never repeats the request's own text.
func runByAnthropic(typ string) string {
	if tool, _, ok := servertools.ParseTool(typ); ok {
		return string(tool)
	}
	if typ == "mcp_toolset" || strings.HasPrefix(typ, "tool_search_tool_") || strings.HasPrefix(typ, "advisor_") {
		return "server_tool"
	}
	return ""
}
