package models

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"image"
	_ "image/gif" // the formats that image.DecodeConfig reads
	_ "image/jpeg"
	_ "image/png"
	"net/http"
	"slices"
	"strings"
)

// TakesPictures reports whether the price catalogue says that a model takes
// pictures; it is false for a model that is not in it. Package modeldb, which
// reads the catalogue, sets it.
var TakesPictures = func(model string) bool { return false }

// BedrockConverse reports whether Bedrock is asked for a model through its Converse
// API, and not with the body of Claude's own. Package bedrock, which decides it,
// sets it.
var BedrockConverse = func(model string) bool { return true }

// KnownForPictures reports whether the catalogue or the model's own name says
// that it takes pictures. Command A+ is not in the catalogue yet.
func KnownForPictures(model string) bool {
	return TakesPictures(model) || strings.Contains(model, "vision") || strings.Contains(model, "command-a-plus")
}

// asRead is req as the translation for route reads it. Only chat completions know a
// function_call and the role function; elsewhere they are a call and its result.
func asRead(route ChatRoute, req *ChatCompletionRequest) *ChatCompletionRequest {
	if route == RouteChat || !slices.ContainsFunc(req.Messages, func(m Message) bool { return m.hasLegacyCall() || m.Role == "function" }) {
		return req
	}
	read := *req
	read.Messages = NormalizeLegacyFunctionCalls(req.Messages)
	return &read
}

// MessagesFor is req's messages as a provider on route is sent them. Pictures and
// files that were left out without a word before the gateway sent them go only
// where the provider is known to take such a one, and never in the second form of an
// attempt (added_parts.go); the same holds for the mark of a tool that failed. The
// answer names what stays behind (OmittedParams). Anything that the gateway always
// sent, or for which it refused the request itself, goes on, and the provider
// decides.
func MessagesFor(route ChatRoute, req *ChatCompletionRequest) []Message {
	req = asRead(route, req)
	messages := withoutParts(req, addedMedia(route, req))
	switch {
	case TakesCacheMarks(route, req):
		if messages = withCacheMarks(messages); route == RouteBedrock {
			messages = withBedrockTTLs(req.Model, messages)
		}
	case route == RouteBedrock:
		messages = withoutCacheMarks(messages)
	}
	failed := func(m Message) bool { return m.IsError }
	if takesErrorMark(route, req) || !slices.ContainsFunc(messages, failed) {
		return messages
	}
	messages = slices.Clone(messages)
	for i := range messages {
		messages[i].IsError = false
	}
	return messages
}

// Added is what the first form of an attempt has and the earlier one has not
// (added_parts.go). The response cache stores it, so a number keeps its meaning.
type Added int

const (
	AddsPart   Added = 1 << iota // something in a message, or a seed
	AddsMarks                    // the marks for a prompt cache
	AddsEffort                   // an effort
	AddsWork                     // an effort with which an answer can take longer

	AddsNothing  Added = 0
	AddsSettings       = AddsMarks | AddsEffort
)

// addedBy is what each name in someSent adds. A schema has a rule of its own. A seed is no
// setting: no prompt cache depends on it, so nothing is lost when a try goes without.
var addedBy = map[string]Added{"reasoning_effort": AddsEffort, "seed": AddsPart}

// AddsParts says what req goes out with on route, in its messages or as a setting, that
// the gateway used to leave out.
func AddsParts(route ChatRoute, req *ChatCompletionRequest) Added {
	before, added := WithoutAddedParts(req), AddsNothing
	same := func(a, b Message) bool { return a.IsError == b.IsError && bytes.Equal(a.Content, b.Content) }
	plain := *req // a cache mark in a message is a setting
	plain.Messages = withoutCacheMarks(req.Messages)
	if !slices.EqualFunc(MessagesFor(route, &plain), MessagesFor(route, WithoutAddedParts(&plain)), same) {
		added |= AddsPart
	}
	if addsCacheMarks(route, req) {
		added |= AddsMarks
	}
	for name, sent := range someSent[route] {
		if sent(req) && !sent(before) {
			added |= addedBy[name]
		}
	}
	if added&AddsEffort != 0 && claudeWorksLonger(req) {
		added |= AddsWork
	}
	return added
}

// ResultPicturesPart names the pictures in the function responses of a Gemini
// client that were left out, as the translators name a field that has no place.
const ResultPicturesPart = "image_unsupported"

// WithoutResultPictures is req without the pictures in its tool results, or req
// itself when there are none.
func WithoutResultPictures(req *ChatCompletionRequest) *ChatCompletionRequest {
	never := mediaRule{concerns: isResult, takes: func(part mediaPart) bool { return part.kind != "image_url" }}
	if !never.leaves(req, "image_url") {
		return req
	}
	without := *req
	without.Messages = withoutParts(req, &never)
	return &without
}

func isResult(m Message) bool { return m.Role == "tool" }

// BedrockTakesResultStatus reports whether the model takes the status of a tool
// result, and pictures in one, through Converse: Claude and Nova do.
// https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_ToolResultBlock.html
// https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_ToolResultContentBlock.html
func BedrockTakesResultStatus(model string) bool {
	return strings.Contains(model, "claude") || strings.Contains(model, "amazon.nova")
}

func takesErrorMark(route ChatRoute, req *ChatCompletionRequest) bool {
	switch route {
	case RouteMessages, RouteMiniMax, RouteGemini:
		return !req.AsBefore
	case RouteBedrock:
		return !req.AsBefore && BedrockTakesResultStatus(strings.ToLower(req.Model))
	}
	return false
}

// mediaRule says which pictures and files of which messages a provider is sent.
type mediaRule struct {
	concerns func(Message) bool
	takes    func(mediaPart) bool
}

func (r *mediaRule) leaves(req *ChatCompletionRequest, kind string) bool {
	return r.count(req, kind) > 0
}

// count is how many parts of a kind stay behind.
func (r *mediaRule) count(req *ChatCompletionRequest, kind string) (n int) {
	if r == nil {
		return 0
	}
	for _, m := range req.Messages {
		if r.concerns(m) && HasMedia(m) {
			for _, part := range m.media().media {
				if part.kind == kind && !r.takes(part) {
					n++
				}
			}
		}
	}
	return n
}

// partsLeft is how many parts of a kind route leaves out of req because they are of
// a kind that it did not send before.
func partsLeft(route ChatRoute, req *ChatCompletionRequest, kind string) int {
	return addedMedia(route, req).count(req, kind)
}

// maxPicture is the largest picture that every provider here takes, as base64:
// Bedrock says 3.75 MB for the picture itself, and so 5 MB for what is sent.
const maxPicture = 5 << 20

// addedMedia is the rule for the pictures and files that the gateway used to leave
// out on route, or nil when req has none that count as such. It saves refused calls
// and is no promise: when a provider refuses a request with one of them, the request
// goes out once more without them all.
func addedMedia(route ChatRoute, req *ChatCompletionRequest) *mediaRule {
	model := strings.ToLower(req.Model)
	converse := route == RouteBedrock && BedrockConverse(req.Model)
	toClaude := route == RouteMessages || route == RouteMiniMax || route == RouteBedrock && !converse
	rule := &mediaRule{concerns: isResult}
	switch {
	case route == RouteCohere: // the pictures of a user message were left out, too
		rule.concerns = func(Message) bool { return true }
	case req.TranslatedFrom == "anthropic": // refused
		return nil
	case req.TranslatedFrom == "" && !toClaude && route != RouteGemini: // sent as they came, or refused
		return nil
	}
	if !slices.ContainsFunc(req.Messages, func(m Message) bool { return rule.concerns(m) && HasMedia(m) }) {
		return nil
	}
	if req.AsBefore {
		rule.takes = func(mediaPart) bool { return false }
		return rule
	}
	limit := pictureLimit{types: []string{"image/png", "image/jpeg", "image/webp", "image/gif"}, side: 8000}
	pictures := countPictures(req)
	var takes bool
	switch {
	case route == RouteCohere:
		// https://docs.cohere.com/docs/models and https://docs.cohere.com/docs/image-inputs
		takes = KnownForPictures(model) && pictures <= 20
	case toClaude:
		// https://platform.claude.com/docs/en/build-with-claude/vision
		takes = (strings.Contains(model, "claude") || KnownForPictures(model)) && pictures <= 100
		if pictures > 20 {
			limit.side = 3000
		}
	case converse:
		// https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_Message.html
		takes = BedrockTakesResultStatus(model) && pictures <= 20
	case route == RouteGemini:
		// https://ai.google.dev/gemini-api/docs/function-calling
		takes = strings.Contains(model, "gemini-")
		limit.types = limit.types[:3]
	default: // the server asks whether the model takes pictures
		takes = true
	}
	rule.takes = func(part mediaPart) bool {
		switch part.kind {
		case "input_audio": // Claude has no place for a sound, and Cohere for neither
			return !toClaude && !converse && route != RouteCohere
		case "file":
			return !converse && route != RouteCohere
		}
		return takes && limit.fits(part)
	}
	return rule
}

// pictureLimit is what a provider takes of a picture that the request carries
// itself. One behind an address can turn out to be anything.
type pictureLimit struct {
	types []string
	side  int
}

func (l pictureLimit) fits(p mediaPart) bool {
	return p.size > 0 && p.size <= maxPicture && slices.Contains(l.types, p.mediaType) && max(p.width, p.height) <= l.side
}

func countPictures(req *ChatCompletionRequest) (n int) {
	for _, m := range req.Messages {
		if HasMedia(m) {
			for _, part := range m.ParsedContent().Parts {
				if part.Type == "image_url" {
					n++
				}
			}
		}
	}
	return n
}

// HasMedia reports whether m has a picture, a file or a sound in it.
func HasMedia(m Message) bool {
	if len(m.Content) == 0 || m.Content[0] == '"' {
		return false
	}
	return slices.ContainsFunc(m.ParsedContent().Parts, func(p ContentPartSummary) bool {
		return p.Type == "image_url" || p.Type == "file" || p.Type == "input_audio"
	})
}

func withoutParts(req *ChatCompletionRequest, rule *mediaRule) []Message {
	if rule == nil {
		return req.Messages
	}
	var messages []Message
	for i, m := range req.Messages {
		if !rule.concerns(m) || !HasMedia(m) {
			continue
		}
		parsed := m.media()
		leaves := func(part mediaPart) bool { return part.kind != "" && !rule.takes(part) }
		if !slices.ContainsFunc(parsed.media, leaves) {
			continue
		}
		var kept []json.RawMessage
		if !slices.ContainsFunc(parsed.media, func(part mediaPart) bool { return part.kind != "" && rule.takes(part) }) {
			_ = json.Unmarshal(parsed.others, &kept)
		} else {
			var parts []json.RawMessage
			_ = json.Unmarshal(m.Content, &parts)
			for j, part := range parts {
				if !leaves(parsed.media[j]) {
					kept = append(kept, part)
				}
			}
		}
		if messages == nil {
			messages = slices.Clone(req.Messages)
		}
		messages[i].Content = joinedParts(kept, req.TranslatedFrom != "", isResult(m))
	}
	if messages == nil {
		return req.Messages
	}
	return messages
}

// joinedParts is the content of a message with parts. A translated one was plain
// text before it had pictures, and is again without them. The texts of a tool result
// that a picture stood between are joined as the guardrails read them (ContentText).
func joinedParts(parts []json.RawMessage, translated, result bool) json.RawMessage {
	var texts []string
	for _, raw := range parts {
		var part struct{ Type, Text string }
		if json.Unmarshal(raw, &part) == nil && part.Type == "text" {
			texts = append(texts, part.Text)
		}
	}
	if translated && len(texts) == len(parts) && (len(parts) == 1 || result) {
		content, _ := json.Marshal(strings.Join(texts, " "))
		return content
	}
	content, _ := json.Marshal(slices.Concat([]json.RawMessage{}, parts)) // [] and not null
	return content
}

// mediaPart is what the rules ask of a part of a message.
type mediaPart struct {
	kind string // the part's type, "" for a text
	// Of a picture that the part carries itself: its type, as said and as its first
	// bytes show, its length in base64, and its sides, 0 when they are not known.
	mediaType           string
	size, width, height int
}

// media is m's content with its media read, one entry for each part, once for each
// content.
func (m Message) media() *ParsedMessageContent {
	parsed := m.ParsedContent()
	parsed.mediaOnce.Do(func() {
		var parts, others []json.RawMessage
		if json.Unmarshal(m.Content, &parts) != nil {
			return
		}
		parsed.media = readMedia(parts)
		for i, part := range parts {
			if parsed.media[i].kind == "" {
				others = append(others, part)
			}
		}
		parsed.others, _ = json.Marshal(others)
	})
	return parsed
}

func readMedia(parts []json.RawMessage) []mediaPart {
	media := make([]mediaPart, len(parts))
	for i, raw := range parts {
		var part struct {
			Type     string          `json:"type"`
			ImageURL json.RawMessage `json:"image_url"`
		}
		if json.Unmarshal(raw, &part) != nil {
			continue
		}
		switch part.Type {
		case "file", "input_audio":
			media[i].kind = part.Type
		case "image_url":
			var picture struct {
				URL string `json:"url"`
			}
			_ = json.Unmarshal(part.ImageURL, &picture)
			media[i] = readPicture(picture.URL)
		}
	}
	return media
}

func readPicture(url string) mediaPart {
	part := mediaPart{kind: "image_url"}
	head, data, ok := strings.Cut(url, ";base64,")
	mediaType, isData := strings.CutPrefix(strings.ToLower(head), "data:")
	if !ok || !isData {
		return part
	}
	part.mediaType, part.size = mediaType, len(data)
	start, _ := base64.StdEncoding.DecodeString(data[:min(len(data), 64)/4*4])
	if found := http.DetectContentType(start); strings.HasPrefix(found, "image/") && found != strings.Replace(mediaType, "image/jpg", "image/jpeg", 1) {
		part.mediaType = "" // it is not what it says, which Claude refuses
	}
	if config, _, err := image.DecodeConfig(base64.NewDecoder(base64.StdEncoding, strings.NewReader(data))); err == nil {
		part.width, part.height = config.Width, config.Height
	}
	return part
}
