package gemini

import (
	"bytes"
	"cmp"
	"encoding/json"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// omittedFields lists the request fields, under their protobuf names, that the
// conversion has no place for. A drop name becomes an HTTP header, so it comes
// from this list, never from the request.
var omittedFields = struct{ request, config []string }{
	request: []string{"labels", "service_tier", "cache_control", "model_armor_config", "output_config", "continuation_token"},
	config: []string{
		"thinking_config", "seed", "presence_penalty", "frequency_penalty", "response_logprobs", "logprobs",
		"response_format", "media_resolution", "speech_config", "image_config",
		"audio_timestamp", "audio_transcription_config", "translation_config", "enable_affective_dialog",
		"enable_enhanced_civic_answers", "routing_config", "model_config",
	},
}

// omittedFieldDrops names the fields that body sets and the conversion leaves
// out, under either spelling of a field.
func omittedFieldDrops(body []byte) []string {
	var request map[string]json.RawMessage
	if json.Unmarshal(body, &request) != nil {
		return nil
	}
	drops := setFields(request, omittedFields.request)
	for _, key := range []string{"generationConfig", "generation_config"} {
		var config map[string]json.RawMessage
		if json.Unmarshal(request[key], &config) == nil {
			drops = append(drops, setFields(config, omittedFields.config)...)
		}
	}
	return drops
}

// thinkingLevel is generationConfig.thinkingConfig.thinkingLevel in the words of chat
// completions, which are the same: https://ai.google.dev/gemini-api/docs/thinking
// A thinkingBudget is a number of tokens and says no level.
func thinkingLevel(body []byte) string {
	type thinking struct {
		Level      string `json:"thinkingLevel"`
		ProtoLevel string `json:"thinking_level"`
	}
	type config struct {
		Thinking      thinking `json:"thinkingConfig"`
		ProtoThinking thinking `json:"thinking_config"`
	}
	var request struct {
		Config      config `json:"generationConfig"`
		ProtoConfig config `json:"generation_config"`
	}
	if json.Unmarshal(body, &request) != nil {
		return ""
	}
	for _, c := range []config{request.Config, request.ProtoConfig} {
		for _, t := range []thinking{c.Thinking, c.ProtoThinking} {
			level := strings.ToLower(cmp.Or(t.Level, t.ProtoLevel))
			if slices.Contains(models.EffortLevels, level) {
				return level
			}
		}
	}
	return ""
}

// onlyALevel reports whether a thinkingConfig asks for nothing but a level, which goes on
// as the request's Effort and is named where it cannot. includeThoughts asks for what the
// answer has anyway when the provider sends it.
func onlyALevel(raw json.RawMessage) bool {
	var config map[string]json.RawMessage
	if json.Unmarshal(raw, &config) != nil {
		return false
	}
	level := false
	for name, value := range config {
		switch name {
		case "thinkingLevel", "thinking_level":
			var text string
			level = json.Unmarshal(value, &text) == nil && slices.Contains(models.EffortLevels, strings.ToLower(text))
		case "includeThoughts", "include_thoughts":
		default:
			return false
		}
	}
	return level
}

func setFields(object map[string]json.RawMessage, names []string) []string {
	var drops []string
	for _, name := range names {
		if name == "thinking_config" && (onlyALevel(object[name]) || onlyALevel(object[jsonName(name)])) {
			continue
		}
		if asksForSomething(name, object[name]) || asksForSomething(name, object[jsonName(name)]) {
			drops = append(drops, name+"_unsupported")
		}
	}
	return drops
}

// asksForSomething is false for an absent field and for a value that is the
// same as leaving the field out. A seed of 0 is a seed.
func asksForSomething(name string, raw json.RawMessage) bool {
	switch value := string(bytes.TrimSpace(raw)); value {
	case "", "null", "false", "{}", "[]", `""`:
		return false
	case "0", "0.0":
		return name == "seed"
	default:
		return !strings.HasSuffix(value, `_UNSPECIFIED"`)
	}
}

// jsonName is the lowerCamelCase spelling of a protobuf field name.
func jsonName(name string) string {
	head, rest, more := strings.Cut(name, "_")
	for more {
		var word string
		word, rest, more = strings.Cut(rest, "_")
		head += strings.ToUpper(word[:1]) + word[1:]
	}
	return head
}
