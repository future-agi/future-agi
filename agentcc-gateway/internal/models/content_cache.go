package models

import (
	"bytes"
	"encoding/json"
	"runtime"
	"strings"
	"sync"
	"weak"
)

// ContentKind classifies a Message.Content JSON value.
type ContentKind uint8

const (
	ContentKindOther ContentKind = iota
	ContentKindString
	ContentKindParts
)

// ContentPartSummary holds the fields inspected across token estimation,
// vision capability checks, and text-only inspection without re-parsing
// large inline media payloads.
type ContentPartSummary struct {
	Type        string
	Text        string
	RawLen      int
	ValidObject bool
}

// ParsedMessageContent is the shared, single-pass summary of a Message.Content
// JSON value reused by token estimation, capability validation, and guardrail
// text-completeness inspection.
type ParsedMessageContent struct {
	Kind             ContentKind
	Text             string
	Parts            []ContentPartSummary
	HasImage         bool
	StrictText       bool
	StrictTextJoined string
}

type parsedContentCache struct {
	once   sync.Once
	parsed *ParsedMessageContent
}

type contentCacheKey struct {
	base weak.Pointer[byte]
	len  int
}

var contentCacheRegistry sync.Map // map[contentCacheKey]*parsedContentCache

func registerContentCache(raw json.RawMessage) {
	if len(raw) == 0 {
		return
	}
	base := &raw[0]
	key := contentCacheKey{base: weak.Make(base), len: len(raw)}
	entry := &parsedContentCache{}
	if _, loaded := contentCacheRegistry.LoadOrStore(key, entry); !loaded {
		runtime.AddCleanup(base, func(k contentCacheKey) {
			contentCacheRegistry.CompareAndDelete(k, entry)
		}, key)
	}
}

// ParsedContent returns a cached single-pass summary of m.Content.
// Messages decoded through ChatCompletionRequest.UnmarshalJSON share one cache
// across value copies (keyed by a weak pointer to the backing Content slice)
// without adding hidden fields to Message, so reflect.DeepEqual on Message
// values stays exact and recycled heap addresses can never collide. Only content
// with an image is kept: the summary of a text is a second copy of it.
// If m.Content is replaced with a different slice, the new slice is parsed.
func (m Message) ParsedContent() *ParsedMessageContent {
	if len(m.Content) > 0 {
		base := &m.Content[0]
		key := contentCacheKey{base: weak.Make(base), len: len(m.Content)}
		if v, ok := contentCacheRegistry.Load(key); ok {
			c := v.(*parsedContentCache)
			var first *ParsedMessageContent
			c.once.Do(func() {
				first = parseMessageContent(m.Content)
				if first.HasImage {
					c.parsed = first
				}
			})
			if first != nil {
				return first
			}
			if c.parsed != nil {
				return c.parsed
			}
		}
	}
	return parseMessageContent(m.Content)
}

func isStrictJSONStringRaw(raw json.RawMessage) (string, bool) {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 || trimmed[0] != '"' {
		return "", false
	}
	var s string
	if err := json.Unmarshal(trimmed, &s); err != nil {
		return "", false
	}
	return s, true
}

func parseMessageContent(raw json.RawMessage) *ParsedMessageContent {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 {
		return &ParsedMessageContent{Kind: ContentKindOther}
	}
	if trimmed[0] == '"' {
		var s string
		if err := json.Unmarshal(trimmed, &s); err == nil {
			return &ParsedMessageContent{
				Kind:             ContentKindString,
				Text:             s,
				StrictText:       true,
				StrictTextJoined: s,
			}
		}
		return &ParsedMessageContent{Kind: ContentKindOther}
	}
	if trimmed[0] != '[' {
		return &ParsedMessageContent{Kind: ContentKindOther}
	}

	var rawParts []json.RawMessage
	if err := json.Unmarshal(trimmed, &rawParts); err != nil || rawParts == nil {
		return &ParsedMessageContent{Kind: ContentKindOther}
	}

	parts := make([]ContentPartSummary, 0, len(rawParts))
	var strictTexts []string
	strictText := true
	allTypesValid := true
	hasImage := false

	for _, rawPart := range rawParts {
		var obj map[string]json.RawMessage
		if err := json.Unmarshal(rawPart, &obj); err != nil || obj == nil {
			strictText = false
			allTypesValid = false
			parts = append(parts, ContentPartSummary{
				RawLen:      len(rawPart),
				ValidObject: false,
			})
			continue
		}

		var (
			partType   string
			partText   string
			typeRaw    json.RawMessage
			textRaw    json.RawMessage
			hasTypeKey bool
			hasTextKey bool
		)
		for k, v := range obj {
			switch k {
			case "type":
				typeRaw = v
				hasTypeKey = true
			case "text":
				textRaw = v
				hasTextKey = true
			default:
				strictText = false
				if !hasTypeKey && strings.EqualFold(k, "type") {
					typeRaw = v
					hasTypeKey = true
				} else if !hasTextKey && strings.EqualFold(k, "text") {
					textRaw = v
					hasTextKey = true
				}
			}
		}

		validForTokenizer := true
		if hasTypeKey {
			if err := json.Unmarshal(typeRaw, &partType); err != nil {
				validForTokenizer = false
				allTypesValid = false
				strictText = false
			}
		}
		if hasTextKey {
			if err := json.Unmarshal(textRaw, &partText); err != nil {
				validForTokenizer = false
				strictText = false
			}
		}

		if partType == "image_url" || partType == "image" {
			hasImage = true
		}

		if strictText {
			strictType, okType := isStrictJSONStringRaw(obj["type"])
			strictVal, okText := isStrictJSONStringRaw(obj["text"])
			if !okType || strictType != "text" || !okText {
				strictText = false
			} else {
				strictTexts = append(strictTexts, strictVal)
			}
		}

		parts = append(parts, ContentPartSummary{
			Type:        partType,
			Text:        partText,
			RawLen:      len(rawPart),
			ValidObject: validForTokenizer,
		})
	}

	res := &ParsedMessageContent{
		Kind:       ContentKindParts,
		Parts:      parts,
		HasImage:   hasImage && allTypesValid,
		StrictText: strictText,
	}
	if strictText {
		res.StrictTextJoined = strings.Join(strictTexts, "\n")
	}
	return res
}
