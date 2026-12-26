package anthropic

import (
	"bytes"
	"encoding/json"
	"fmt"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// LackedTool is the refusal of a request with custom tools, which Anthropic does not have.
// MiniMax gets such a tool as it was sent, also through an entry that says so only by its
// address: nobody says whether it takes one.
func (p *Provider) LackedTool(req *models.ChatCompletionRequest) error {
	if p.minimax || common.VendorAt(p.baseURL, "minimax", "api.minimax.io", "api.minimaxi.com", "api.minimax.chat") != "" {
		return nil
	}
	return common.RefuseCustomTools(common.EntryName(p.id), req)
}

// translateRequest preserves MiniMax's thinking options and client-side history
// when the gateway translates a chat request to the Messages API.
func (p *Provider) translateRequest(req *models.ChatCompletionRequest) (*anthropicRequest, error) {
	if err := p.LackedTool(req); err != nil {
		return nil, err
	}
	ar, err := translateRequest(req)
	if err != nil || !p.minimax {
		return ar, err
	}
	ar.Thinking = req.Extra["thinking"]
	if raw := req.Extra["output_config"]; len(raw) > 0 {
		var extraCfg *anthropicOutputConfig
		if err := json.Unmarshal(raw, &extraCfg); err != nil {
			return nil, fmt.Errorf("invalid output_config: %w", err)
		}
		if extraCfg != nil {
			if ar.OutputConfig == nil {
				ar.OutputConfig = &anthropicOutputConfig{}
			}
			if extraCfg.Format != nil {
				ar.OutputConfig.Format = extraCfg.Format
			}
			if extraCfg.Effort != "" {
				ar.OutputConfig.Effort = extraCfg.Effort
			}
		}
	}
	if raw := req.Extra["reasoning_effort"]; len(raw) > 0 {
		if ar.OutputConfig == nil {
			ar.OutputConfig = &anthropicOutputConfig{}
		}
		if ar.OutputConfig.Effort == "" {
			if err := json.Unmarshal(raw, &ar.OutputConfig.Effort); err != nil {
				return nil, fmt.Errorf("invalid reasoning_effort: %w", err)
			}
		}
	}
	index := 0
	for _, msg := range req.Messages {
		if msg.Role == "system" {
			continue
		}
		if index >= len(ar.Messages) {
			break
		}
		if msg.Role == "assistant" {
			var thinking []json.RawMessage
			if len(msg.ThinkingBlocks) > 0 {
				if err := json.Unmarshal(msg.ThinkingBlocks, &thinking); err != nil {
					return nil, fmt.Errorf("invalid thinking_blocks: %w", err)
				}
			} else if msg.ReasoningContent != "" {
				block, _ := json.Marshal(anthropicContentBlock{Type: "thinking", Thinking: msg.ReasoningContent})
				thinking = append(thinking, block)
			}
			if len(thinking) > 0 {
				rawContent := bytes.TrimSpace(ar.Messages[index].Content)
				var content []json.RawMessage
				switch {
				case len(rawContent) == 0 || bytes.Equal(rawContent, []byte("null")):
					// No existing content blocks.
				case rawContent[0] == '[':
					if err := json.Unmarshal(rawContent, &content); err != nil {
						return nil, fmt.Errorf("invalid assistant content: %w", err)
					}
				case rawContent[0] == '"':
					var text string
					if err := json.Unmarshal(rawContent, &text); err != nil {
						return nil, fmt.Errorf("invalid assistant content: %w", err)
					}
					if text != "" {
						block, err := json.Marshal(anthropicContentBlock{Type: "text", Text: text})
						if err != nil {
							return nil, err
						}
						content = []json.RawMessage{block}
					}
				default:
					return nil, fmt.Errorf("invalid assistant content: unexpected JSON token")
				}
				ar.Messages[index].Content, err = json.Marshal(append(thinking, content...))
				if err != nil {
					return nil, err
				}
			}
		}
		index++
	}
	return ar, nil
}
