package bedrock

import (
	"fmt"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Converse has no toolChoice for "no tool now". A request without tools says it, but
// Converse refuses one whose history has calls: "The toolConfig field must be defined
// when using toolUse and toolResult content blocks." An agent that asks for its last
// answer sends exactly that, with tool_choice none or without tools.
//
// Claude keeps its tools and gets Anthropic's own {"type": "none"} beside them, in
// additionalModelRequestFields. toolConfig.toolChoice stays empty then: Converse refuses
// the two together. For every other family the calls and their results go out as text,
// as AWS's own LangChain integration sends them (_convert_tool_blocks_to_text in
// langchain_aws/chat_models/bedrock_converse.py).

// takesClaudesNone reports whether a request that forbids tools can say so in
// Anthropic's words: to a Claude, with tools, after a call.
func takesClaudesNone(modelID string, req *models.ChatCompletionRequest) bool {
	mode, _, err := classifyToolChoice(req.ToolChoice)
	if err != nil || mode != "none" || !strings.Contains(modelID, "anthropic.claude") {
		return false
	}
	declared, called := false, false
	for _, tool := range req.Tools {
		declared = declared || tool.IsFunction()
	}
	for _, msg := range req.Messages {
		called = called || msg.Role == "tool" || len(msg.ToolCalls) > 0
	}
	return declared && called
}

func hasToolBlock(msg converseMessage) bool {
	return slices.ContainsFunc(msg.Content, func(p converseContentPart) bool { return p.ToolUse != nil || p.ToolResult != nil })
}

// withoutToolBlocks is messages with every call and every result as text. The pictures
// of a result stay pictures, behind its text.
func withoutToolBlocks(messages []converseMessage) []converseMessage {
	names := map[string]string{}
	for i, msg := range messages {
		var parts []converseContentPart
		changed := false
		for _, part := range msg.Content {
			switch {
			case part.ToolUse != nil:
				names[part.ToolUse.ToolUseID] = part.ToolUse.Name
				parts, changed = append(parts, textPart(fmt.Sprintf("[Called %s with parameters: %s]", part.ToolUse.Name, part.ToolUse.Input))), true
			case part.ToolResult != nil:
				parts, changed = append(parts, resultAsText(names[part.ToolResult.ToolUseID], part.ToolResult)...), true
			default:
				parts = append(parts, part)
			}
		}
		if changed {
			messages[i].Content = parts
		}
	}
	return messages
}

func resultAsText(name string, result *converseToolResult) []converseContentPart {
	var text strings.Builder
	parts := []converseContentPart{{}}
	for _, part := range result.Content {
		if part.Text != nil {
			text.WriteString(*part.Text)
		} else {
			parts = append(parts, part)
		}
	}
	what := "Tool output"
	if result.Status == "error" {
		what = "Tool error"
	}
	if name != "" {
		what += " of " + name
	}
	parts[0] = textPart(fmt.Sprintf("[%s: %s]", what, text.String()))
	return parts
}

func textPart(text string) converseContentPart { return converseContentPart{Text: &text} }
