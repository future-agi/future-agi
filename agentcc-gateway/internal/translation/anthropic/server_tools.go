package anthropic

import (
	"bytes"
	"encoding/json"
	"fmt"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/servertools"
)

// LeaveOutServerTools takes the tools that Anthropic runs itself out of req, which is the
// translation of body for another API, and names them, as the translation from Gemini
// does. The translation makes functions of the client of them: a model would call one,
// and nobody would run the call.
//
// Where the request is about such a tool, because it has no other or its tool_choice asks
// for it, an answer without the tool would only look like one, so it is refused. One that
// an earlier turn has called stays: then the client runs it.
// https://platform.claude.com/docs/en/agents-and-tools/tool-use/tool-reference
func LeaveOutServerTools(body []byte, req *models.ChatCompletionRequest) (drops []string, refusal *models.APIError) {
	if !bytes.Contains(body, []byte(`"tools"`)) {
		return nil, nil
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
		return nil, nil
	}
	var kept []models.Tool
	var wanted string
	for i, tool := range asked.Tools {
		run := runByAnthropic(tool.Type)
		if run == "" || calledBefore(req, tool.Name) {
			kept = append(kept, req.Tools[i])
			continue
		}
		if wanted == "" || tool.Name == asked.ToolChoice.Name {
			wanted = run
		}
		if drop := run + "_unsupported"; !slices.Contains(drops, drop) {
			drops = append(drops, drop)
		}
		if tool.Name != "" && tool.Name == asked.ToolChoice.Name {
			kept = nil
			break
		}
	}
	if len(drops) == 0 {
		return nil, nil
	}
	if len(kept) == 0 {
		return nil, models.ErrBadRequest("server_tool_unsupported", fmt.Sprintf(
			"The tool %s runs at Anthropic, and the model %q is not served over the Anthropic Messages API here, so nobody would run it. "+
				"Only a Claude model that is served over that API can use it. Choose one, or offer the model a function of your own.", wanted, req.Model))
	}
	req.Tools = kept
	return drops, nil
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

func calledBefore(req *models.ChatCompletionRequest, tool string) bool {
	return slices.ContainsFunc(req.Messages, func(m models.Message) bool {
		return slices.ContainsFunc(m.ToolCalls, func(call models.ToolCall) bool { return call.Function.Name == tool })
	})
}
