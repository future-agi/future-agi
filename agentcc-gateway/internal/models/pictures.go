package models

import (
	"encoding/json"
	"slices"
	"strings"
)

// TakesPictures reports whether the price catalogue says that a model takes
// pictures; it is false for a model that is not in it. Package modeldb, which
// reads the catalogue, sets it.
var TakesPictures = func(model string) bool { return false }

// maxResultPicture is the largest picture that every provider here takes.
const maxResultPicture = 5 << 20

// PicturesFor is req's messages for a provider on route, without the pictures
// that the provider would refuse the whole request for, and whether there were
// any: the answer then names them. It concerns pictures that were left out
// without a word before the gateway sent them, so that a request that worked is
// not refused for them now. A picture that the gateway always sent, or for
// which it refused the request itself, goes on and the provider decides.
func PicturesFor(route ChatRoute, req *ChatCompletionRequest) ([]Message, bool) {
	takes := pictureRule(route, req)
	if takes == nil {
		return req.Messages, false
	}
	return withoutPictures(req.Messages, func(m Message) bool { return m.Role == "tool" || route == RouteCohere }, takes)
}

// WithoutResultPictures is messages without the pictures in tool results, and
// whether there were any.
func WithoutResultPictures(messages []Message) ([]Message, bool) {
	return withoutPictures(messages, func(m Message) bool { return m.Role == "tool" }, func(string) bool { return false })
}

func withoutPictures(list []Message, where func(Message) bool, takes func(url string) bool) ([]Message, bool) {
	concerned := func(m Message) bool { return where(m) && m.ParsedContent().HasImage }
	if !slices.ContainsFunc(list, concerned) {
		return list, false
	}
	messages, left := slices.Clone(list), false
	for i := range messages {
		if !concerned(messages[i]) {
			continue
		}
		var parts []json.RawMessage
		if json.Unmarshal(messages[i].Content, &parts) != nil {
			continue
		}
		kept := slices.DeleteFunc(parts, func(raw json.RawMessage) bool {
			var part struct {
				Type     string `json:"type"`
				ImageURL struct {
					URL string `json:"url"`
				} `json:"image_url"`
			}
			return json.Unmarshal(raw, &part) == nil && part.Type == "image_url" && !takes(part.ImageURL.URL)
		})
		if len(kept) == len(parts) {
			continue
		}
		left = true
		messages[i].Content, _ = json.Marshal(kept)
	}
	return messages, left
}

// pictureRule says which pictures the provider takes, by their address. It is
// nil when the provider decides.
func pictureRule(route ChatRoute, req *ChatCompletionRequest) func(url string) bool {
	never := func(string) bool { return false }
	model := strings.ToLower(req.Model)
	if route == RouteCohere {
		// https://docs.cohere.com/docs/models and https://docs.cohere.com/docs/image-inputs
		if !KnownForPictures(model) {
			return never
		}
		inline := inlinePicture("image/png", "image/jpeg", "image/webp", "image/gif")
		return func(url string) bool { return strings.HasPrefix(url, "https://") || inline(url) }
	}
	switch {
	case req.TranslatedFrom == "anthropic":
		return nil // refused before
	case route == RouteMessages || route == RouteMiniMax || route == RouteBedrock && strings.HasPrefix(model[strings.LastIndex(model, "/")+1:], "anthropic."):
		// https://platform.claude.com/docs/en/build-with-claude/vision
		if !strings.Contains(model, "claude") && !KnownForPictures(model) {
			return never
		}
	case req.TranslatedFrom == "" && route != RouteGemini:
		return nil // a chat client's own
	case route == RouteBedrock:
		// https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_ToolResultContentBlock.html
		if !BedrockTakesResultStatus(req.Model) {
			return never
		}
	case route == RouteGemini:
		// https://ai.google.dev/gemini-api/docs/function-calling
		if !strings.Contains(model, "gemini-") {
			return never
		}
		return inlinePicture("image/png", "image/jpeg", "image/webp")
	}
	return inlinePicture("image/png", "image/jpeg", "image/webp", "image/gif")
}

// KnownForPictures reports whether the catalogue or the model's own name says
// that it takes pictures. Command A+ is not in the catalogue yet.
func KnownForPictures(model string) bool {
	return TakesPictures(model) || strings.Contains(model, "vision") || strings.Contains(model, "command-a-plus")
}

// inlinePicture takes a picture that the request carries itself, of these types
// and not too large. One behind an address can turn out to be neither.
func inlinePicture(types ...string) func(string) bool {
	return func(url string) bool {
		head, data, ok := strings.Cut(url, ";base64,")
		mediaType, isData := strings.CutPrefix(strings.ToLower(head), "data:")
		return ok && isData && slices.Contains(types, mediaType) && len(data)/4*3 <= maxResultPicture
	}
}
