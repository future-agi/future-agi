package models

import (
	"bytes"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"maps"
	"slices"
	"strings"
)

const maxJSONNestingDepth = 256

// ErrJSONTooDeep is returned when a JSON payload exceeds maxJSONNestingDepth.
var ErrJSONTooDeep = errors.New("json nesting depth exceeds limit")

// checkJSONDepth performs a single linear O(n) pass over raw JSON bytes to
// reject deeply nested objects/arrays before json.Unmarshal allocates deep stacks.
func checkJSONDepth(data []byte, maxDepth int) error {
	depth := 0
	inString := false
	escaped := false
	for _, b := range data {
		if inString {
			if escaped {
				escaped = false
				continue
			}
			if b == '\\' {
				escaped = true
			} else if b == '"' {
				inString = false
			}
			continue
		}
		switch b {
		case '"':
			inString = true
		case '{', '[':
			depth++
			if depth > maxDepth {
				return ErrJSONTooDeep
			}
		case '}', ']':
			if depth > 0 {
				depth--
			}
		}
	}
	return nil
}

// ChatCompletionRequest represents an OpenAI-compatible chat completion request.
type ChatCompletionRequest struct {
	// TranslatedFrom names the dialect a gateway route translated this
	// request from ("anthropic" for /v1/messages, "google" for the GenAI
	// routes); empty for a caller's own chat request. It is never sent.
	TranslatedFrom string `json:"-"`
	// FormatBefore is the response format that a translated request went out with
	// before the gateway carried the schema of its answer over (added_parts.go).
	FormatBefore *ResponseFormat `json:"-"`
	// These mark the earlier form of an attempt: every adapter sends the schema of its
	// answer, those of its functions, its messages, and these of its settings as it did
	// before the gateway added anything to a client's request (added_parts.go).
	SchemaAsBefore   bool  `json:"-"`
	ToolsAsBefore    bool  `json:"-"`
	AsBefore         bool  `json:"-"`
	SettingsAsBefore Added `json:"-"`
	// ToolWords keeps how the functions go to Gemini, so that a hold, a note and an
	// attempt ask it once (gemini_tool_schema.go). nil works, too.
	ToolWords *ToolWords `json:"-"`
	// CountDense lets billing.EstimateInputTokens count the messages by
	// tokenizer.EstimateDenseTokens. It is set on the copy that a strict budget sizes.
	CountDense bool `json:"-"`

	Model               string          `json:"model"`
	Messages            []Message       `json:"messages"`
	Temperature         *float64        `json:"temperature,omitempty"`
	TopP                *float64        `json:"top_p,omitempty"`
	N                   *int            `json:"n,omitempty"`
	Stream              bool            `json:"stream,omitempty"`
	StreamOptions       *StreamOptions  `json:"stream_options,omitempty"`
	Stop                json.RawMessage `json:"stop,omitempty"`
	MaxTokens           *int            `json:"max_tokens,omitempty"`
	MaxCompletionTokens *int            `json:"max_completion_tokens,omitempty"`
	PresencePenalty     *float64        `json:"presence_penalty,omitempty"`
	FrequencyPenalty    *float64        `json:"frequency_penalty,omitempty"`
	LogitBias           map[string]int  `json:"logit_bias,omitempty"`
	Logprobs            *bool           `json:"logprobs,omitempty"`
	TopLogprobs         *int            `json:"top_logprobs,omitempty"`
	User                string          `json:"user,omitempty"`
	Seed                *int            `json:"seed,omitempty"`
	Tools               []Tool          `json:"tools,omitempty"`
	ToolChoice          json.RawMessage `json:"tool_choice,omitempty"`
	ParallelToolCalls   *bool           `json:"parallel_tool_calls,omitempty"`
	ResponseFormat      *ResponseFormat `json:"response_format,omitempty"`
	ServiceTier         string          `json:"service_tier,omitempty"`
	Modalities          []string        `json:"modalities,omitempty"`
	Audio               *AudioConfig    `json:"audio,omitempty"`

	// Extra captures unknown fields for pass-through to providers.
	Extra map[string]json.RawMessage `json:"-"`

	// HasUnknownMessageFields is set during UnmarshalJSON when any decoded
	// message object was null or contained a key outside the canonical wire set
	// (role, content, name, tool_calls, function_call, tool_call_id,
	// thinking_blocks, reasoning_content, annotations), avoiding a second
	// full-body JSON parse.
	HasUnknownMessageFields bool `json:"-"`
}

// IsMessagesThinkingLevel reports whether level is one of the canonical
// reasoning_effort values produced by /v1/messages translation.
func IsMessagesThinkingLevel(level string) bool {
	switch level {
	case "minimal", "low", "medium", "high":
		return true
	default:
		return false
	}
}

// IsTranslatedMessagesReasoningEffort reports whether raw is a canonical
// reasoning_effort level produced by /v1/messages translation on req.
func IsTranslatedMessagesReasoningEffort(req *ChatCompletionRequest, raw json.RawMessage) bool {
	if req == nil || req.TranslatedFrom != "anthropic" {
		return false
	}
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) < 2 || trimmed[0] != '"' {
		return false
	}
	var level string
	if json.Unmarshal(trimmed, &level) != nil {
		return false
	}
	return IsMessagesThinkingLevel(level)
}

// AudioConfig represents OpenAI's audio configuration for chat completions
// with audio output modality.
type AudioConfig struct {
	Voice  string `json:"voice,omitempty"`
	Format string `json:"format,omitempty"` // "pcm16"|"mp3"|"opus"|"flac"|"wav"
}

// UnmarshalJSON implements single-pass unmarshaling to capture unknown fields
// without parsing large payloads twice (eliminating 2x CPU/memory amplification).
func skipJSONWS(data []byte, pos int) int {
	for pos < len(data) {
		switch data[pos] {
		case ' ', '\t', '\r', '\n':
			pos++
		default:
			return pos
		}
	}
	return pos
}

func skipJSONString(data []byte, pos int) int {
	pos++ // skip opening '"'
	for pos < len(data) {
		if data[pos] == '\\' {
			pos += 2
			continue
		}
		if data[pos] == '"' {
			return pos + 1
		}
		pos++
	}
	return pos
}

// skipJSONValue returns the end offset of a syntactically valid JSON value
// starting at pos (after json.Valid has already confirmed data is valid JSON).
func skipJSONValue(data []byte, pos int) int {
	pos = skipJSONWS(data, pos)
	if pos >= len(data) {
		return pos
	}
	switch data[pos] {
	case '"':
		return skipJSONString(data, pos)
	case '{', '[':
		depth := 1
		pos++
		for pos < len(data) && depth > 0 {
			switch data[pos] {
			case '"':
				pos = skipJSONString(data, pos)
			case '{', '[':
				depth++
				pos++
			case '}', ']':
				depth--
				pos++
			default:
				pos++
			}
		}
		return pos
	default:
		for pos < len(data) {
			switch data[pos] {
			case ' ', '\t', '\r', '\n', ',', '}', ']':
				return pos
			default:
				pos++
			}
		}
		return pos
	}
}

// countJSONItems returns how many objects and nulls the list in data starts
// with, and 0 for any other value. Any other item is an error, so it needs no
// room. json.Valid has already confirmed data.
func countJSONItems(data []byte) int {
	pos := skipJSONWS(data, 0)
	if pos >= len(data) || data[pos] != '[' {
		return 0
	}
	items := 0
	for pos = skipJSONWS(data, pos+1); pos < len(data) && (data[pos] == '{' || data[pos] == 'n'); items++ {
		pos = skipJSONWS(data, skipJSONValue(data, pos))
		if pos < len(data) && data[pos] == ',' {
			pos = skipJSONWS(data, pos+1)
		}
	}
	return items
}

// unreadRoom is how many items get their room before the first one is read. A
// longer list is read once without keeping its items: a request that ends in an
// error at an early item must not take the memory of all the others.
const unreadRoom = 1000

// unmarshalList is json.Unmarshal into a list that gets its size first. A list
// that grows while it is read exists twice each time it grows. checked says that
// each item is known to be readable. Without it a list inside a list that is
// itself read twice would be read once more each time.
func unmarshalList[T any](data []byte, list *[]T, checked bool) error {
	n := countJSONItems(data)
	if n > unreadRoom && !checked && !readableItems[T](data) {
		n = 0
	}
	if n > 0 && *list == nil {
		*list = make([]T, 0, n)
	}
	return json.Unmarshal(data, list)
}

// checkList is the error of json.Unmarshal into a []T. A list without an error is
// not built.
func checkList[T any](data []byte) error {
	if countJSONItems(data) > 0 && readableItems[T](data) {
		return nil
	}
	var list []T
	return json.Unmarshal(data, &list)
}

// readableItems says whether each item of the list in data can be read as a T.
func readableItems[T any](data []byte) bool {
	for pos := skipJSONWS(data, skipJSONWS(data, 0)+1); pos < len(data) && data[pos] != ']'; pos = nextJSONMember(data, pos) {
		start := pos
		pos = skipJSONValue(data, pos)
		var item T
		if json.Unmarshal(data[start:pos], &item) != nil {
			return false
		}
	}
	return true
}

func (r *ChatCompletionRequest) UnmarshalJSON(data []byte) error {
	if err := checkJSONDepth(data, maxJSONNestingDepth); err != nil {
		return err
	}
	if !json.Valid(data) {
		var raw map[string]json.RawMessage
		return json.Unmarshal(data, &raw)
	}

	pos := skipJSONWS(data, 0)
	if pos >= len(data) {
		var raw map[string]json.RawMessage
		return json.Unmarshal(data, &raw)
	}
	if bytes.Equal(bytes.TrimSpace(data[pos:]), []byte("null")) {
		return nil
	}
	if data[pos] != '{' {
		var raw map[string]json.RawMessage
		return json.Unmarshal(data, &raw)
	}

	before := *r
	pos = skipJSONWS(data, pos+1)
	for pos < len(data) && data[pos] != '}' {
		keyEnd := skipJSONString(data, pos)
		var k string
		if err := json.Unmarshal(data[pos:keyEnd], &k); err != nil {
			return err
		}
		pos = skipJSONWS(data, keyEnd)
		pos = skipJSONWS(data, pos+1) // skip ':'
		valStart := pos
		valEnd := skipJSONValue(data, valStart)
		v := data[valStart:valEnd]

		var err error
		switch k {
		case "model":
			err = json.Unmarshal(v, &r.Model)
		case "messages":
			var msgs []Message
			var hasUnknown bool
			msgs, hasUnknown, err = decodeMessagesWithWireCheck(v, nil, new(int))
			if err == nil {
				r.Messages = msgs
				r.HasUnknownMessageFields = hasUnknown
			}
		case "temperature":
			err = json.Unmarshal(v, &r.Temperature)
		case "top_p":
			err = json.Unmarshal(v, &r.TopP)
		case "n":
			err = json.Unmarshal(v, &r.N)
		case "stream":
			err = json.Unmarshal(v, &r.Stream)
		case "stream_options":
			err = json.Unmarshal(v, &r.StreamOptions)
		case "stop":
			err = json.Unmarshal(v, &r.Stop)
		case "max_tokens":
			err = json.Unmarshal(v, &r.MaxTokens)
		case "max_completion_tokens":
			err = json.Unmarshal(v, &r.MaxCompletionTokens)
		case "presence_penalty":
			err = json.Unmarshal(v, &r.PresencePenalty)
		case "frequency_penalty":
			err = json.Unmarshal(v, &r.FrequencyPenalty)
		case "logit_bias":
			if err = json.Unmarshal(v, &r.LogitBias); err != nil {
				err = logitBiasError(v, err)
			}
		case "logprobs":
			err = json.Unmarshal(v, &r.Logprobs)
		case "top_logprobs":
			err = json.Unmarshal(v, &r.TopLogprobs)
		case "user":
			err = json.Unmarshal(v, &r.User)
		case "seed":
			err = json.Unmarshal(v, &r.Seed)
		case "tools":
			err = unmarshalList(v, &r.Tools, false)
		case "tool_choice":
			err = json.Unmarshal(v, &r.ToolChoice)
		case "parallel_tool_calls":
			err = json.Unmarshal(v, &r.ParallelToolCalls)
		case "response_format":
			err = json.Unmarshal(v, &r.ResponseFormat)
		case "service_tier":
			err = json.Unmarshal(v, &r.ServiceTier)
		case "modalities":
			err = json.Unmarshal(v, &r.Modalities)
		case "audio":
			err = json.Unmarshal(v, &r.Audio)
		default:
			if n, plain := chatShape.field([]byte(k)); n >= 0 && !plain {
				// Read the body again with each of these fields under its exact
				// name. It has no other spelling of them then.
				*r = before
				return r.UnmarshalJSON(ChatOneKey(data))
			}
			// Validate case-insensitive duplicates of typed routing/framing
			// fields so they fail identically to struct unmarshaling.
			send := true
			switch {
			case strings.EqualFold(k, "model"):
				var tmp string
				err = json.Unmarshal(v, &tmp)
				send = false
			case strings.EqualFold(k, "stream"):
				var tmp bool
				err = json.Unmarshal(v, &tmp)
				send = false
			case strings.EqualFold(k, "messages"):
				send = false // the messages are sent once, as they were read
			case strings.EqualFold(k, "background"):
				send = k == "background"
			case strings.EqualFold(k, "session_id"):
				send = k == "session_id"
			}
			if err == nil && send {
				if r.Extra == nil {
					r.Extra = make(map[string]json.RawMessage)
				}
				r.Extra[k] = bytes.Clone(v)
			}
		}
		if err != nil {
			var ue *json.UnmarshalTypeError
			if errors.As(err, &ue) && ue.Field == "" {
				ue.Field = k
			}
			return err
		}

		pos = skipJSONWS(data, valEnd)
		if pos < len(data) && data[pos] == ',' {
			pos = skipJSONWS(data, pos+1)
		}
	}

	return nil
}

// decodeMessagesWithWireCheck adds the messages of raw to msgs, or to a new list
// of their number when msgs is nil, as it is for a body. Clone gives it the list
// that it fills. entries counts the messages of the request that have an entry
// (maxRequestEntries). The bool is for HasUnknownMessageFields.
func decodeMessagesWithWireCheck(raw json.RawMessage, msgs []Message, entries *int) ([]Message, bool, error) {
	return decodeMessages(raw, msgs, entries, true)
}

// decodeMessages is decodeMessagesWithWireCheck. Without keep it only reads: it
// gives no messages, and the error if there is one.
func decodeMessages(raw json.RawMessage, msgs []Message, entries *int, keep bool) ([]Message, bool, error) {
	trimmed := bytes.TrimSpace(raw)
	if bytes.Equal(trimmed, []byte("null")) {
		return nil, false, nil
	}
	if len(trimmed) == 0 || trimmed[0] != '[' {
		var msgs []Message
		return nil, false, json.Unmarshal(trimmed, &msgs)
	}

	checked := msgs != nil // Clone wrote raw itself
	if msgs == nil && keep {
		n := countJSONItems(trimmed)
		if n > unreadRoom {
			if _, _, err := decodeMessages(trimmed, nil, nil, false); err != nil {
				return nil, false, err
			}
			checked = true
		}
		msgs = make([]Message, 0, n)
	}
	var walk keyWalk
	hasUnknown := false
	pos := skipJSONWS(trimmed, 1)
	for pos < len(trimmed) && trimmed[pos] != ']' {
		elemEnd := skipJSONValue(trimmed, pos)
		elem := trimmed[pos:elemEnd]
		if bytes.Equal(elem, []byte("null")) {
			hasUnknown = true
			if keep {
				msgs = append(msgs, Message{})
			}
		} else if len(elem) == 0 || elem[0] != '{' {
			var fallback []Message
			return nil, false, json.Unmarshal(trimmed, &fallback)
		} else {
			var msg Message
			needFallback := false
			fpos := skipJSONWS(elem, 1)
			for fpos < len(elem) && elem[fpos] != '}' {
				keyEnd := skipJSONString(elem, fpos)
				var k string
				if err := json.Unmarshal(elem[fpos:keyEnd], &k); err != nil {
					var fallback []Message
					return nil, false, json.Unmarshal(trimmed, &fallback)
				}
				fpos = skipJSONWS(elem, keyEnd)
				fpos = skipJSONWS(elem, fpos+1) // skip ':'
				if !keep {
					switch k {
					case "content", "thinking_blocks", "annotations", "reasoning_details", "images":
						k = "" // kept as it came: no error, and nothing to copy
					}
				}
				var valEnd int
				if k == "content" {
					walk.edits = walk.edits[:0]
					valEnd = walk.value(elem, fpos, ContentPartShape)
				} else {
					valEnd = skipJSONValue(elem, fpos)
				}
				val := elem[fpos:valEnd]

				var err error
				switch k {
				case "role":
					err = json.Unmarshal(val, &msg.Role)
				case "content":
					if msg.Content = bytes.Clone(val); len(walk.edits) > 0 {
						msg.Content = walk.apply(elem[:valEnd], fpos)
					}
				case "name":
					err = json.Unmarshal(val, &msg.Name)
				case "tool_calls":
					if keep {
						err = unmarshalList(val, &msg.ToolCalls, checked)
					} else {
						err = checkList[ToolCall](val)
					}
				case "function_call":
					err = json.Unmarshal(val, &msg.FunctionCall)
				case "tool_call_id":
					err = json.Unmarshal(val, &msg.ToolCallID)
				case "thinking_blocks":
					msg.ThinkingBlocks = bytes.Clone(val)
				case "reasoning_content":
					err = json.Unmarshal(val, &msg.ReasoningContent)
				case "annotations":
					msg.Annotations = bytes.Clone(val)
				case "is_error":
					hasUnknown = true
					// No field of the chat API: another value than true or
					// false is passed over, as every unknown field is.
					_ = json.Unmarshal(val, &msg.IsError)
				case "prefix":
					hasUnknown = true
					err = json.Unmarshal(val, &msg.Prefix)
				case "audio":
					hasUnknown = true
					err = json.Unmarshal(val, &msg.Audio)
				case "refusal":
					hasUnknown = true
					err = json.Unmarshal(val, &msg.Refusal)
				case "reasoning":
					hasUnknown = true
					err = json.Unmarshal(val, &msg.Reasoning)
				case "reasoning_details":
					hasUnknown = true
					msg.ReasoningDetails = bytes.Clone(val)
				case "images":
					hasUnknown = true
					msg.Images = bytes.Clone(val)
				default:
					hasUnknown = true
					if isFoldedMessageField(k) {
						needFallback = true
					}
				}
				if err != nil {
					return nil, false, err
				}

				fpos = skipJSONWS(elem, valEnd)
				if fpos < len(elem) && elem[fpos] == ',' {
					fpos = skipJSONWS(elem, fpos+1)
				}
			}
			if needFallback {
				msg = Message{}
				if err := json.Unmarshal(elem, &msg); err != nil {
					return nil, false, err
				}
				msg.Content = OneKeyPerField(msg.Content, ContentPartShape)
			}
			if keep {
				if *entries < maxRequestEntries && registerContentCache(msg.Content) {
					*entries++
				}
				msgs = append(msgs, msg)
			}
		}

		pos = skipJSONWS(trimmed, elemEnd)
		if pos < len(trimmed) && trimmed[pos] == ',' {
			pos = skipJSONWS(trimmed, pos+1)
		}
	}
	return msgs, hasUnknown, nil
}

func isFoldedMessageField(k string) bool {
	for _, name := range [...]string{
		"role", "content", "name", "tool_calls", "function_call", "tool_call_id",
		"prefix", "audio", "refusal", "thinking_blocks",
		"reasoning_content", "reasoning", "reasoning_details",
		"annotations", "images",
	} {
		if strings.EqualFold(k, name) {
			return true
		}
	}
	return false
}

// logitBiasError names the first logit_bias entry that does not decode, by its
// token id; err, from decoding the whole map, names only the map.
func logitBiasError(raw json.RawMessage, err error) error {
	var entries map[string]json.RawMessage
	if json.Unmarshal(raw, &entries) != nil {
		return err
	}
	for _, token := range slices.Sorted(maps.Keys(entries)) {
		var bias int
		var ue *json.UnmarshalTypeError
		if errors.As(json.Unmarshal(entries[token], &bias), &ue) {
			ue.Field = "logit_bias." + token
			return ue
		}
	}
	return err
}

// MarshalJSON implements custom marshaling to include extra fields. The provider
// adapters call it directly: json.Marshal would check and copy the result once more.
func (r ChatCompletionRequest) MarshalJSON() ([]byte, error) {
	type Alias ChatCompletionRequest
	data, err := json.Marshal((*Alias)(&r))
	if err != nil {
		return nil, err
	}
	if len(r.Extra) == 0 {
		return data, nil
	}
	// Merge extra fields into the JSON object.
	var obj map[string]json.RawMessage
	if err := json.Unmarshal(data, &obj); err != nil {
		return nil, err
	}
	for k, v := range r.Extra {
		if k == "parallel_tool_calls" && r.ParallelToolCalls != nil {
			continue
		}
		obj[k] = v
	}
	return json.Marshal(obj)
}

type Message struct {
	Role       string          `json:"role"`
	Content    json.RawMessage `json:"content,omitempty"`
	Name       string          `json:"name,omitempty"`
	ToolCalls  []ToolCall      `json:"tool_calls,omitempty"`
	ToolCallID string          `json:"tool_call_id,omitempty"`
	// IsError marks the result of a tool that failed. The chat completions API
	// has no field for it, so an OpenAI-compatible upstream is not sent it.
	IsError bool `json:"is_error,omitempty"`
	// CacheMarks are the marks of a Messages client on blocks of this message
	// (cache_marks.go).
	CacheMarks []CacheMark `json:"-"`
	// FunctionCall is the legacy form of one call. Read calls with
	// FunctionCalls, which lists both forms.
	FunctionCall *FunctionCall `json:"function_call,omitempty"`
	// Prefix marks a last assistant message for the model to continue (Mistral,
	// DeepSeek beta). Only an upstream that documents it is sent it.
	Prefix bool `json:"prefix,omitempty"`
	// Audio is also used on follow-up requests with only its reusable ID.
	Audio   *MessageAudio `json:"audio,omitempty"`
	Refusal *string       `json:"refusal,omitempty"`
	// ThinkingBlocks carries Anthropic extended-thinking content blocks on the
	// canonical OpenAI Message.  Non-standard field (LiteLLM convention); present
	// only when the upstream provider returned thinking blocks.  JSON key is
	// "thinking_blocks" (omitempty) so round-trips through providers that do not
	// understand it are silent.
	ThinkingBlocks json.RawMessage `json:"thinking_blocks,omitempty"`
	// ReasoningContent carries the model's surfaced thinking summary (Gemini
	// thought summaries, DeepSeek/LiteLLM convention). Non-standard OpenAI
	// field, omitempty so it's silent for providers that don't emit it.
	ReasoningContent string `json:"reasoning_content,omitempty"`
	// OpenRouter continuation state is opaque: retain provider extensions so
	// the exact assistant reply can be replayed on the next tool turn.
	Reasoning        string          `json:"reasoning,omitempty"`
	ReasoningDetails json.RawMessage `json:"reasoning_details,omitempty"`
	// Annotations carries source citations in OpenAI's own url_citation shape,
	// which is what its web-search responses use.  Populated from Anthropic's
	// web_search_result_location citations; omitempty so it is silent for
	// providers and requests that produce none.
	Annotations json.RawMessage `json:"annotations,omitempty"`
	// Images preserves generated image payloads (including provider metadata)
	// on OpenAI-compatible responses. Managed requests refuse this response-only
	// field: priced input images must use the bounded content-part shape.
	Images json.RawMessage `json:"images,omitempty"`
	// Option marks the text of an option of a picture or sound call in the view that the
	// checks read (requestview). A provider reads it beside what the caller says, so the
	// rules on the length, the language and the topic of that do not count it.
	Option bool `json:"-"`
	// Sample marks an Option that has numbers of persons in it by chance: a picture or a
	// sound in base64, which is long too, or an identifier of a user. The checks on personal
	// data and on injected instructions pass it over.
	Sample bool `json:"-"`
}

// MessageAudio is generated chat audio (or an ID-only reference to prior audio).
// Keep text explicit so privacy handling can redact the transcript separately
// from the opaque encoded audio, which cannot be screened as text.
type MessageAudio struct {
	ID         string `json:"id,omitempty"`
	Data       string `json:"data,omitempty"`
	ExpiresAt  int64  `json:"expires_at,omitempty"`
	Transcript string `json:"transcript,omitempty"`
}

type ToolCall struct {
	ID   string `json:"id"`
	Type string `json:"type"`
	// Function has the name and the input of a custom tool's call as well
	// (ToolTypeCustom).
	Function FunctionCall `json:"function"`
	// Native Gemini uses the ID marker; OpenRouter keeps signatures here.
	ExtraContent json.RawMessage `json:"extra_content,omitempty"`
}

// NewToolCallID returns a random tool call id in the format call_{hex16}, for
// providers whose function calls carry no id of their own.
func NewToolCallID() string {
	b := make([]byte, 8)
	_, _ = rand.Read(b)
	return "call_" + hex.EncodeToString(b)
}

type FunctionCall struct {
	Name      string `json:"name"`
	Arguments string `json:"arguments"`
}

type Tool struct {
	Type           string       `json:"type"`
	Function       ToolFunction `json:"function"`
	AllowedCallers []string     `json:"allowed_callers,omitzero"`

	// Raw holds the caller's original bytes for a tool that is not a plain
	// "function" — Anthropic's server tools (web_search_20250305 and the
	// versions after it, code_execution, ...) are executed by the provider and
	// carry their own fields: max_uses, allowed_domains, user_location.  None
	// of those fit ToolFunction, so re-marshalling this struct would silently
	// strip them.  Keeping the bytes lets the entry reach the provider exactly
	// as it was written, and lets a provider that does not support it answer
	// with its own error instead of the gateway inventing one.
	Raw json.RawMessage `json:"-"`
	// CacheMark is the mark of a Messages client on this tool (cache_marks.go).
	CacheMark *CacheMark `json:"-"`
	// DeclaredName is the name that the client gave a function whose Function.Name was
	// shortened for the provider, "" for any other. A policy goes by it; nobody is sent it.
	DeclaredName string `json:"-"`
}

// UnmarshalJSON keeps the original bytes of a non-function tool.  New server
// tool types ship regularly, so the test is "not a function" rather than a list
// of known type strings that would need editing for each one.
func (t *Tool) UnmarshalJSON(data []byte) error {
	type toolAlias Tool
	var a toolAlias
	if err := json.Unmarshal(data, &a); err != nil {
		return err
	}
	*t = Tool(a)
	// Keep the caller's bytes for anything that is not a plain function tool.
	// A declared non-function type is one such entry. So is an entry that
	// names no function at all: Gemini's provider-executed tools are written
	// as a bare {"google_search": {}}, with no type to declare, and without
	// its own bytes an entry like that reaches the provider as an empty
	// function and is dropped.
	if (t.Type != "" && t.Type != "function") || t.Function.Name == "" {
		t.Raw = append(json.RawMessage(nil), data...)
	}
	return nil
}

// builtinCapabilityAliases maps every spelling of a provider-executed tool to
// the one name it is known by.
//
// The Google SDKs write these in camelCase and the OpenAI-compatible clients
// in snake_case, and a provider treats both as the same capability. So a
// policy must too: with only the supplied spelling to go on, deny:
// [code_execution] let {"codeExecution":{}} straight through to the upstream.
var builtinCapabilityAliases = map[string]string{
	"google_search":           "google_search",
	"googleSearch":            "google_search",
	"google_search_retrieval": "google_search_retrieval",
	"googleSearchRetrieval":   "google_search_retrieval",
	"url_context":             "url_context",
	"urlContext":              "url_context",
	"code_execution":          "code_execution",
	"codeExecution":           "code_execution",
}

// CanonicalCapability returns the one name a built-in capability is known by.
//
// Every side of an authorization decision must call this: the identity read
// off a request, and each entry of an allow or deny list an operator wrote.
// Normalizing one side alone leaves the other spelling unmatched, which is a
// bypass rather than a cosmetic inconsistency. A name it does not recognize —
// an ordinary function, a server tool belonging to another provider — is
// returned unchanged, so function-name semantics are untouched.
func CanonicalCapability(name string) string {
	if canonical, ok := builtinCapabilityAliases[name]; ok {
		return canonical
	}
	return name
}

// CapabilitySpellings returns every name a capability is written as, its
// canonical one first.
//
// For a matcher that takes glob patterns rather than exact names, canonicalizing
// alone is not enough: an operator who denied "*Execution" would stop matching
// once the name became code_execution. Testing each spelling keeps a pattern
// written either way working, and a denylist fails closed on any of them.
func CapabilitySpellings(name string) []string {
	canonical := CanonicalCapability(name)
	spellings := []string{canonical}
	for spelling, c := range builtinCapabilityAliases {
		if c == canonical && spelling != canonical {
			spellings = append(spellings, spelling)
		}
	}
	if name != canonical {
		// The name as supplied, when it is not one of the known aliases.
		if !slices.Contains(spellings, name) {
			spellings = append(spellings, name)
		}
	}
	return spellings
}

// CanonicalCapabilities normalizes a policy list in place of the caller
// writing the loop.
func CanonicalCapabilities(names []string) []string {
	out := make([]string, 0, len(names))
	for _, name := range names {
		out = append(out, CanonicalCapability(name))
	}
	return out
}

// Capability reports the one thing a tools entry asks the provider to do: the
// function or the custom tool it declares, or the provider-executed tool it names.
//
// Policy and provider must read a tool's identity from here, and only from
// here. They used to disagree: the tool-policy plugin read Function.Name while
// a provider chose what to forward from Type, so an entry declaring
// {"type": "code_execution", "function": {"name": "get_weather"}} passed a
// policy that allowed get_weather and then forwarded code_execution. An entry
// written as a bare {"google_search": {}} names no function at all, so a
// policy denying google_search never matched it.
//
// A declared type that is not "function" wins, because that is what a provider
// forwards. ContradictsItsType reports the entry that declares both.
func (t ToolReading) Capability() string {
	if t.Type == ToolTypeCustom {
		if name := t.OwnName(); name != "" {
			return name // the application's own, as a function's
		}
	}
	if t.Type != "" && t.Type != "function" {
		return CanonicalCapability(t.Type)
	}
	if t.Function.Name != "" {
		// An application's own function name, exactly as written. Resolving it
		// through the alias table would make a custom function called
		// "codeExecution" the same identity as the built-in code_execution,
		// and a policy naming either would then cover both.
		return t.Function.Name
	}
	return CanonicalCapability(t.only)
}

// Capability is that of the entry under the exact names of its members.
func (t Tool) Capability() string { return t.reading().Capability() }

// NamesBuiltinCapability reports whether this entry asks for a tool the
// provider runs itself, rather than an application function.
//
// Alias equivalence applies to those and only to those: two spellings of
// google_search are one capability, while two spellings of a function name are
// two different functions.
func (t ToolReading) NamesBuiltinCapability() bool {
	if t.IsFunction() {
		return false
	}
	name := t.Type
	if name == "" || name == "function" {
		name = t.only
	}
	_, known := builtinCapabilityAliases[name]
	return known
}

// NamesBuiltinCapability is that of the entry under the exact names of its members.
func (t Tool) NamesBuiltinCapability() bool { return t.reading().NamesBuiltinCapability() }

// IsBuiltinCapability reports whether a name is a recognized spelling of a
// tool the provider runs itself.
func IsBuiltinCapability(name string) bool {
	_, known := builtinCapabilityAliases[name]
	return known
}

// IsFunction reports whether the entry declares a plain function, which is
// the one shape the canonical struct describes in full.
func (t Tool) IsFunction() bool {
	return (t.Type == "function" || t.Type == "") && t.Function.Name != ""
}

// ContradictsItsType reports an entry that declares a non-function capability
// and a function name at the same time, or two names for one custom tool. Such an entry asks for two different
// things, and whichever one a reader picks, the other is silently ignored.
func (t ToolReading) ContradictsItsType() bool {
	return t.Type != "" && t.Type != "function" && t.Function.Name != "" || t.twoNames()
}

// MarshalJSON replays those bytes, so a server tool survives the round trip
// through the canonical struct on every provider path.
func (t Tool) MarshalJSON() ([]byte, error) {
	if len(t.Raw) > 0 {
		return t.Raw, nil
	}
	type toolAlias Tool
	return json.Marshal(toolAlias(t))
}

type ToolFunction struct {
	Name        string          `json:"name"`
	Description string          `json:"description,omitempty"`
	Parameters  json.RawMessage `json:"parameters,omitempty"`
	Strict      *bool           `json:"strict,omitempty"`
}

type ResponseFormat struct {
	Type       string          `json:"type"`
	JSONSchema json.RawMessage `json:"json_schema,omitempty"`
}

type StreamOptions struct {
	IncludeUsage bool `json:"include_usage,omitempty"`
}
