package models

import (
	"bytes"
	"cmp"
	"encoding/json"
	"fmt"
	"slices"
	"strings"
)

// CacheMark is the mark of a Messages client on a block of its request: the provider
// keeps the request up to the end of that block, and one that begins with the same is
// read from there for less. A chat message has no place for most of these blocks, so
// the mark stands beside it and says where the block ends. MessagesFor writes it into
// the content for the providers that take it, and nobody else is sent it.
//
// Claude: https://platform.claude.com/docs/en/build-with-claude/prompt-caching
// Bedrock: https://docs.aws.amazon.com/bedrock/latest/userguide/prompt-caching.html
type CacheMark struct {
	TTL string // "1h", "5m", or "" for the provider's own

	// One of these: the last block of the message, the call with this number (from 1),
	// the part of a content that has parts, or, in a content that is one text, the
	// first After of its Of bytes.
	End       bool
	Call      int
	Part      int
	After, Of int
}

// Control is the mark as the Messages API writes it, nil for none.
func (m *CacheMark) Control() json.RawMessage {
	if m == nil {
		return nil
	}
	control, _ := json.Marshal(struct {
		Type string `json:"type"`
		TTL  string `json:"ttl,omitempty"`
	}{"ephemeral", m.TTL})
	return control
}

// BlockMark is the mark on the call with this number of an assistant message, or, for
// 0, on the result of a tool: the blocks that a chat message has outside its content.
func (m Message) BlockMark(call int) *CacheMark {
	for i, mark := range m.CacheMarks {
		if mark.End && call == len(m.ToolCalls) || call > 0 && mark.Call == call {
			return &m.CacheMarks[i]
		}
	}
	return nil
}

// TakesCacheMarks reports whether route sends the marks of req: Claude's own API does,
// and Bedrock for a model with a cache, but not the earlier form of an attempt
// (added_parts.go).
func TakesCacheMarks(route ChatRoute, req *ChatCompletionRequest) bool {
	switch route {
	case RouteMessages, RouteMiniMax:
		return req.SettingsAsBefore&AddsMarks == 0
	case RouteBedrock:
		return req.SettingsAsBefore&AddsMarks == 0 && bedrockKeeps(req.Model)
	}
	return false
}

// bedrockKeeps reports whether the model is in Amazon's table of those with cache
// checkpoints (the page above), or a newer Claude. Bedrock refuses a mark for others.
func bedrockKeeps(model string) bool {
	switch family, version := claudeVersion(model); family {
	case "opus", "haiku":
		return version >= 405
	case "sonnet":
		return version >= 406
	case "fable", "mythos":
		return true
	}
	return slices.ContainsFunc([]string{"amazon.nova-pro", "amazon.nova-lite", "amazon.nova-micro", "amazon.nova-2-lite"},
		func(nova string) bool { return strings.Contains(strings.ToLower(model), nova) })
}

// AsksHourWrite reports whether a mark asks for an hour in the cache, which costs more
// than the usual five minutes.
func (r *ChatCompletionRequest) AsksHourWrite() bool {
	return r.someMark(func(mark CacheMark, _ string) bool { return mark.TTL == "1h" })
}

// AtCost is req as its cost counts on route: without its marks when they ask for an hour
// and route is sent none.
func AtCost(route ChatRoute, req *ChatCompletionRequest) *ChatCompletionRequest {
	if !req.AsksHourWrite() || TakesCacheMarks(route, req) && (route != RouteBedrock || bedrockTTL(req.Model, "1h") != "") {
		return req
	}
	without := *req
	without.Messages, without.Tools = slices.Clone(req.Messages), slices.Clone(req.Tools)
	for i := range without.Messages {
		without.Messages[i].CacheMarks = nil
	}
	for i := range without.Tools {
		without.Tools[i].CacheMark = nil
	}
	return &without
}

// someMark reports whether some mark beside the messages is as is says. role is that
// of its message, or "" for one on a tool.
func (r *ChatCompletionRequest) someMark(is func(mark CacheMark, role string) bool) bool {
	return slices.ContainsFunc(r.Tools, func(t Tool) bool { return t.CacheMark != nil && is(*t.CacheMark, "") }) ||
		slices.ContainsFunc(r.Messages, func(m Message) bool {
			return slices.ContainsFunc(m.CacheMarks, func(mark CacheMark) bool { return is(mark, m.Role) })
		})
}

// addsCacheMarks reports whether route is sent a mark that the gateway used to leave
// out: Claude's API got those of the system text only, without their time, and Bedrock
// none.
func addsCacheMarks(route ChatRoute, req *ChatCompletionRequest) bool {
	if !TakesCacheMarks(route, req) {
		return false
	}
	if route == RouteBedrock {
		return hasCacheMarks(req)
	}
	return req.someMark(func(mark CacheMark, role string) bool { return role != "system" || mark.TTL != "" })
}

// SettingText is what a setting of req asks for, so that a refusal of it holds for those
// that ask for the same: an effort's level, and of cache marks which blocks have one and
// for how long, not where they stand, for that moves on with each turn of a conversation.
func (r *ChatCompletionRequest) SettingText(setting Added) string {
	if setting == AddsEffort {
		return cmp.Or(ClaudeEffort(r), string(r.Extra[reasoningEffort]))
	}
	var text strings.Builder
	if setting != AddsMarks {
		return ""
	}
	r.someMark(func(mark CacheMark, role string) bool {
		fmt.Fprintln(&text, role, mark.TTL, mark.Call > 0)
		return false
	})
	for _, m := range r.Messages { // a chat client's own
		if own := bytes.Count(m.Content, cacheControl); own > 0 {
			fmt.Fprintln(&text, m.Role, own, bytes.Contains(m.Content, []byte(`"1h"`)))
		}
	}
	return text.String()
}

// hasCacheMarks reports whether req has a mark, a chat client's own on a part of a
// content included.
func hasCacheMarks(req *ChatCompletionRequest) bool {
	return req.someMark(func(CacheMark, string) bool { return true }) ||
		slices.ContainsFunc(req.Messages, func(m Message) bool { return bytes.Contains(m.Content, cacheControl) })
}

var cacheControl = []byte(`"cache_control"`)

// leavesCacheMarks reports whether a mark of req stays behind on route.
func leavesCacheMarks(route ChatRoute, req *ChatCompletionRequest) bool {
	switch {
	case route == RouteBedrock && TakesCacheMarks(route, req): // Nova has none on a tool
		return !BedrockTakesToolMark(req.Model) && slices.ContainsFunc(req.Tools, func(t Tool) bool { return t.CacheMark != nil }) ||
			req.AsksHourWrite() && bedrockTTL(req.Model, "1h") == ""
	case route == RouteChat, route == RouteMessages, route == RouteMiniMax: // those of the system text go in its content
		return !TakesCacheMarks(route, req) && req.someMark(func(_ CacheMark, role string) bool { return role != "system" })
	}
	return hasCacheMarks(req)
}

// BedrockToolMark is the cache_control of a tool for Bedrock, nil for none.
func BedrockToolMark(req *ChatCompletionRequest, tool Tool) json.RawMessage {
	if tool.CacheMark == nil || !TakesCacheMarks(RouteBedrock, req) || !BedrockTakesToolMark(req.Model) {
		return nil
	}
	mark := *tool.CacheMark
	mark.TTL = bedrockTTL(req.Model, mark.TTL)
	return mark.Control()
}

// bedrockTTL is the time of a mark for a model that has a cache on Bedrock: an hour for a
// Claude, and "" for the usual five minutes. Bedrock can refuse any other where it is
// written.
func bedrockTTL(model, ttl string) string {
	if ttl == "1h" && BedrockTakesToolMark(model) {
		return ttl
	}
	return ""
}

// withBedrockTTLs is messages with the times that Bedrock takes.
func withBedrockTTLs(model string, messages []Message) []Message {
	messages = slices.Clone(messages)
	for i := range messages {
		m := &messages[i]
		m.CacheMarks = slices.Clone(m.CacheMarks)
		for j := range m.CacheMarks {
			m.CacheMarks[j].TTL = bedrockTTL(model, m.CacheMarks[j].TTL)
		}
		if !bytes.Contains(m.Content, []byte(`"ttl"`)) {
			continue
		}
		m.Content = eachPart(m.Content, func(_, _ int, part map[string]json.RawMessage) bool {
			var mark CacheMark
			if json.Unmarshal(part["cache_control"], &mark) != nil || mark.TTL == "" {
				return false
			}
			mark.TTL = bedrockTTL(model, mark.TTL)
			part["cache_control"] = mark.Control()
			return true
		})
	}
	return messages
}

// BedrockTakesToolMark reports whether the model takes a cache point among the tools.
func BedrockTakesToolMark(model string) bool {
	return strings.Contains(strings.ToLower(model), "claude")
}

// TakeCacheMarks gives r, a Clone of original, its marks and its effort: they have no field
// in the JSON of a chat request.
func (r *ChatCompletionRequest) TakeCacheMarks(original *ChatCompletionRequest) {
	if original == nil {
		return
	}
	r.Effort, r.EffortByProgram = original.Effort, original.EffortByProgram
	for i := range min(len(r.Messages), len(original.Messages)) {
		r.Messages[i].CacheMarks = slices.Clone(original.Messages[i].CacheMarks)
	}
	for i := range min(len(r.Tools), len(original.Tools)) {
		r.Tools[i].CacheMark = original.Tools[i].CacheMark // never written to
	}
}

// withCacheMarks is messages with each mark that stands on a part of a content in that
// part, as cache_control. Those that stand on a block outside of it stay for BlockMark.
func withCacheMarks(messages []Message) []Message {
	if !slices.ContainsFunc(messages, func(m Message) bool { return len(m.CacheMarks) > 0 }) {
		return messages
	}
	messages = slices.Clone(messages)
	for i := range messages {
		m := &messages[i]
		outside := func(mark CacheMark) bool {
			return mark.Call > 0 || mark.End && (m.Role == "tool" || len(m.ToolCalls) > 0)
		}
		within := slices.DeleteFunc(slices.Clone(m.CacheMarks), outside)
		if len(within) > 0 {
			m.Content = markedContent(m.Content, within)
		}
		m.CacheMarks = slices.DeleteFunc(slices.Clone(m.CacheMarks), func(mark CacheMark) bool { return !outside(mark) })
	}
	return messages
}

// markedContent is content with marks in it. One whose place is gone, because a check
// changed the text, is left out.
func markedContent(content json.RawMessage, marks []CacheMark) json.RawMessage {
	type textPart struct {
		Type    string          `json:"type"`
		Text    string          `json:"text"`
		Control json.RawMessage `json:"cache_control,omitempty"`
	}
	var text string
	if json.Unmarshal(content, &text) == nil {
		var parts []textPart
		from := 0
		for _, mark := range marks {
			after := mark.After
			if mark.End || after == mark.Of {
				after = len(text)
			} else if len(text) != mark.Of {
				continue
			}
			if after > from {
				parts = append(parts, textPart{"text", text[from:after], mark.Control()})
				from = after
			}
		}
		if len(parts) == 0 {
			return content
		}
		if from < len(text) {
			parts = append(parts, textPart{Type: "text", Text: text[from:]})
		}
		marked, _ := json.Marshal(parts)
		return marked
	}
	return eachPart(content, func(i, count int, part map[string]json.RawMessage) bool {
		for _, mark := range marks {
			if mark.End && i == count-1 || !mark.End && mark.Part == i {
				part["cache_control"] = mark.Control()
				return true
			}
		}
		return false
	})
}

// withoutCacheMarks is messages without any mark, for an adapter that would send one in
// a part of a content.
func withoutCacheMarks(messages []Message) []Message {
	marked := func(m Message) bool { return len(m.CacheMarks) > 0 || bytes.Contains(m.Content, cacheControl) }
	if !slices.ContainsFunc(messages, marked) {
		return messages
	}
	messages = slices.Clone(messages)
	for i := range messages {
		m := &messages[i]
		if m.CacheMarks = nil; bytes.Contains(m.Content, cacheControl) {
			m.Content = eachPart(m.Content, func(_, _ int, part map[string]json.RawMessage) bool {
				_, had := part["cache_control"]
				delete(part, "cache_control")
				return had
			})
		}
	}
	return messages
}

// eachPart is content with the parts that change says it changed. A content without
// parts stays as it is.
func eachPart(content json.RawMessage, change func(i, count int, part map[string]json.RawMessage) bool) json.RawMessage {
	var parts []json.RawMessage
	if json.Unmarshal(content, &parts) != nil {
		return content
	}
	changed := false
	for i, raw := range parts {
		var part map[string]json.RawMessage
		if json.Unmarshal(raw, &part) == nil && part != nil && change(i, len(parts), part) {
			parts[i], _ = json.Marshal(part)
			changed = true
		}
	}
	if !changed {
		return content
	}
	written, err := json.Marshal(parts)
	if err != nil {
		return content
	}
	return written
}
