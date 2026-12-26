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
// for it, an answer without the tool would only look like one, so it is refused. A
// conversation that holds results of the tool goes on without it: what they said is in the
// answers of the model. One that an earlier turn has called stays: then the client runs it.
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
			Type string `json:"type"`
			Name string `json:"name"`
		} `json:"tool_choice"`
		Messages []struct {
			Content json.RawMessage `json:"content"`
		} `json:"messages"`
	}
	if json.Unmarshal(body, &asked) != nil || len(asked.Tools) != len(req.Tools) {
		return nil, nil
	}
	var kept []models.Tool
	var wanted string
	usedBefore := false
	for i, tool := range asked.Tools {
		run, result := runByAnthropic(tool.Type)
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
		for _, m := range asked.Messages {
			usedBefore = usedBefore || holdsResult(m.Content, result)
		}
	}
	if len(drops) == 0 {
		return nil, nil
	}
	forced := asked.ToolChoice.Type == "tool" || asked.ToolChoice.Type == "any"
	if len(kept) == 0 && usedBefore && !forced {
		req.Tools, req.ToolChoice, req.ParallelToolCalls = nil, nil, nil
		return drops, nil
	}
	if len(kept) == 0 {
		return nil, models.ErrBadRequest("server_tool_unsupported", fmt.Sprintf(
			"The tool %s runs at Anthropic, and the model %q is not served over the Anthropic Messages API here, so nobody would run it. "+
				"Only a Claude model that is served over that API can use it. Choose one, or offer the model a function of your own.", wanted, req.Model))
	}
	req.Tools = kept
	return drops, nil
}

// runByAnthropic is the family of a tool that Anthropic runs, "" for any other, and how the
// types of the blocks with its results end. The family goes into a header, so it never
// repeats the request's own text.
func runByAnthropic(typ string) (family, result string) {
	tool, _, ok := servertools.ParseTool(typ)
	switch {
	case ok:
		return string(tool), string(tool) + "_tool_result"
	case typ == "mcp_toolset":
		return "server_tool", "mcp_tool_result"
	case strings.HasPrefix(typ, "tool_search_tool_"):
		return "server_tool", "tool_search_tool_result"
	case strings.HasPrefix(typ, "advisor_"):
		return "server_tool", "advisor_tool_result"
	}
	return "", ""
}

func holdsResult(content json.RawMessage, result string) bool {
	var blocks []struct {
		Type string `json:"type"`
	}
	if !bytes.Contains(content, []byte(result)) || json.Unmarshal(content, &blocks) != nil {
		return false
	}
	for _, block := range blocks {
		if strings.HasSuffix(block.Type, result) {
			return true
		}
	}
	return false
}

func calledBefore(req *models.ChatCompletionRequest, tool string) bool {
	return slices.ContainsFunc(req.Messages, func(m models.Message) bool {
		return slices.ContainsFunc(m.ToolCalls, func(call models.ToolCall) bool { return call.Function.Name == tool })
	})
}
