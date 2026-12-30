package openai

import (
	"encoding/json"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func (p *Provider) isGroq() bool {
	return p.isAt("groq", groqHost)
}

// normalizeGroqThinking maps canonical thinking/reasoning request parameters to
// the exact parameter contract accepted by each Groq reasoning model family.
// Operates on a cloned Extra map so the caller's request is never mutated.
func (p *Provider) normalizeGroqThinking(req *models.ChatCompletionRequest) {
	if req == nil || len(req.Extra) == 0 {
		return
	}
	_, hasThinking := req.Extra["thinking"]
	_, hasEffort := req.Extra["reasoning_effort"]
	_, hasFormat := req.Extra["reasoning_format"]
	_, hasInclude := req.Extra["include_reasoning"]
	_, hasReasoning := req.Extra["reasoning"]
	if !hasThinking && !hasEffort && !hasFormat && !hasInclude && !hasReasoning {
		return
	}

	extra := make(map[string]json.RawMessage, len(req.Extra)+2)
	for k, v := range req.Extra {
		extra[k] = v
	}

	// Extract requested thinking intent from canonical thinking/reasoning objects
	// or reasoning_effort before removing Groq-rejected top-level keys.
	var effort string
	disabled := false
	enabled := false

	if raw, ok := extra["reasoning_effort"]; ok {
		var s string
		if json.Unmarshal(raw, &s) == nil {
			effort = strings.ToLower(strings.TrimSpace(s))
			if effort == "none" {
				disabled = true
			} else if effort != "" {
				enabled = true
			}
		}
	}
	if raw, ok := extra["thinking"]; ok {
		var obj struct {
			Type         string `json:"type"`
			BudgetTokens *int   `json:"budget_tokens"`
		}
		if json.Unmarshal(raw, &obj) == nil {
			switch strings.ToLower(strings.TrimSpace(obj.Type)) {
			case "disabled":
				disabled = true
				enabled = false
				effort = "none"
			case "enabled", "adaptive":
				enabled = true
				disabled = false
				if effort == "" || effort == "none" {
					if obj.BudgetTokens != nil && *obj.BudgetTokens == 0 {
						disabled = true
						enabled = false
						effort = "none"
					} else if obj.BudgetTokens != nil && *obj.BudgetTokens <= 2048 {
						effort = "low"
					} else if obj.BudgetTokens != nil && *obj.BudgetTokens >= 16384 {
						effort = "high"
					} else {
						effort = "medium"
					}
				}
			}
		}
		// Groq rejects top-level "thinking" with HTTP 400.
		delete(extra, "thinking")
	}
	if raw, ok := extra["reasoning"]; ok {
		var obj struct {
			Effort  string `json:"effort"`
			Exclude *bool  `json:"exclude"`
		}
		if json.Unmarshal(raw, &obj) == nil {
			if e := strings.ToLower(strings.TrimSpace(obj.Effort)); e != "" && effort == "" {
				effort = e
				if e == "none" {
					disabled = true
				} else {
					enabled = true
				}
			}
			if obj.Exclude != nil && *obj.Exclude && !enabled {
				disabled = true
			}
		}
		delete(extra, "reasoning")
	}

	m := strings.ToLower(resolveModelName(req.Model))
	switch {
	case strings.Contains(m, "qwen3"):
		// Qwen3 on Groq accepts only reasoning_effort "none"|"default" and
		// reasoning_format "parsed"|"raw"|"hidden"; rejects include_reasoning.
		delete(extra, "include_reasoning")
		if disabled {
			extra["reasoning_effort"] = json.RawMessage(`"none"`)
		} else if enabled || effort != "" {
			extra["reasoning_effort"] = json.RawMessage(`"default"`)
			if _, ok := extra["reasoning_format"]; !ok {
				extra["reasoning_format"] = json.RawMessage(`"parsed"`)
			}
		}

	case strings.Contains(m, "gpt-oss"):
		// GPT-OSS on Groq accepts reasoning_effort "low"|"medium"|"high" and
		// include_reasoning bool; rejects reasoning_format and "none"/"default"/"minimal".
		delete(extra, "reasoning_format")
		if disabled {
			delete(extra, "reasoning_effort")
			extra["include_reasoning"] = json.RawMessage(`false`)
		} else if enabled || effort != "" {
			switch effort {
			case "minimal", "low":
				extra["reasoning_effort"] = json.RawMessage(`"low"`)
			case "high", "max", "xhigh":
				extra["reasoning_effort"] = json.RawMessage(`"high"`)
			default:
				extra["reasoning_effort"] = json.RawMessage(`"medium"`)
			}
			if _, ok := extra["include_reasoning"]; !ok {
				extra["include_reasoning"] = json.RawMessage(`true`)
			}
		}

	case strings.Contains(m, "deepseek-r1") || strings.Contains(m, "qwq"):
		// DeepSeek-R1 and QwQ on Groq accept reasoning_format only; reject
		// reasoning_effort and include_reasoning.
		delete(extra, "reasoning_effort")
		delete(extra, "include_reasoning")
		if disabled {
			extra["reasoning_format"] = json.RawMessage(`"hidden"`)
		} else if _, ok := extra["reasoning_format"]; !ok && (enabled || effort != "") {
			extra["reasoning_format"] = json.RawMessage(`"parsed"`)
		}
	}

	if len(extra) == 0 {
		req.Extra = nil
	} else {
		req.Extra = extra
	}
}
