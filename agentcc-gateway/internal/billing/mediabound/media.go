// Package mediabound is the most tokens that a content part can count as.
package mediabound

import (
	"regexp"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// ModelRow is what the size of a part depends on.
type ModelRow struct {
	ID            string // as the call is sent, such as openai/gpt-5.5
	ContextLength int    // 0 when unknown
	NoFiles       bool   // the catalogue lists the model's inputs, and a file is none of them
}

// Bound is the most a part can count as. AudioTokens are priced as audio.
// FeeMicros is what reading the part costs beside its tokens, without our markup.
type Bound struct {
	Tokens, AudioTokens int
	FeeMicros           int64
}

const (
	// A page is the 3,000 text tokens that Anthropic calls typical for a full one,
	// and at most 1,568 for its image
	// (platform.claude.com/docs/en/build-with-claude/pdf-support).
	pageText, pageImage = 3_000, 1_568
	PageTokens          = pageText + pageImage
	// For a model that takes no files OpenRouter has a PDF read by Mistral OCR:
	// $2 for 1,000 pages, $2.20 in the US
	// (openrouter.ai/docs/guides/overview/multimodal/pdfs). Mistral reads at most
	// 1,000 pages of a file (docs.mistral.ai/resources/known-limitations). Both
	// read on 23 December 2026.
	readingMicros, ReadingPages = 2_200, 1_000
)

// PDFBound is the bound of a PDF with this many pages. OpenAI sends the text and
// an image of each page, and publishes no size for the two: the image counts as
// the largest one that the model takes.
func PDFBound(pages int, row ModelRow) Bound {
	page := PageTokens
	if id := exactName(row.ID); strings.HasPrefix(id, "openai/") {
		page = pageText + max(pageImage, imageTokens[id])
	}
	return Bound{Tokens: pages * page, FeeMicros: ReadingFeeMicros(pages, row)}
}

// ReadingFeeMicros is the fee for reading a PDF, 0 for a model that takes files.
func ReadingFeeMicros(pages int, row ModelRow) int64 {
	if !row.NoFiles {
		return 0
	}
	return int64(min(pages, ReadingPages)) * readingMicros
}

// imageTokens is the most that one image counts as, at the highest detail. A
// model whose maker publishes no number is not here, and no name stands for
// another: gpt-4o-mini counts 33 times what gpt-4o does. From the makers' pages,
// read on 24 December 2026:
//   - developers.openai.com/api/docs/guides/images-vision: patches times the
//     model's factor, or base plus tiles. That a high-detail image has at most 8
//     tiles (4 x 2 at 2048 x 768) is calculated here, the page does not say it.
//   - platform.claude.com/docs/en/build-with-claude/vision: 4,784 for Claude 4.7
//     and later, 1,568 for all other models.
//   - aistudio.google.com/docs/media-resolution: 2,240 for the Gemini 3 and 4
//     models, which the page calls approximate. It has no maximum for Gemini 2.5.
//   - docs.mistral.ai/capabilities/vision: (width * height) / 784 capped at
//     1540 x 1540 = 3,025 tokens for Mistral Large 3, Medium 3, Small 3.2, and
//     Ministral 3.
var imageTokens = map[string]int{
	"openai/gpt-6-astra": 36_001, "openai/gpt-5.6-sol": 36_001, "openai/gpt-5.6-terra": 36_001, "openai/gpt-5.6-luna": 36_001,
	"openai/gpt-5.5": 12_001, "openai/gpt-5.4": 12_001, "openai/gpt-5.4-mini": 12_001, "openai/gpt-5.4-nano": 12_001,
	"openai/gpt-5.2": 7_374, "openai/gpt-5.1": 1_190, "openai/gpt-5": 1_190,
	"openai/gpt-5-mini": 36_001, "openai/gpt-5-nano": 45_001, "openai/o4-mini": 51_601,
	"openai/gpt-4.1": 1_445, "openai/gpt-4.1-mini": 9_955, "openai/gpt-4.1-nano": 73_801,
	"openai/gpt-4o": 1_445, "openai/gpt-4o-mini": 48_169, "openai/gpt-4-turbo": 1_445,
	"openai/o1": 1_275, "openai/o1-pro": 1_275, "openai/o3": 1_275,

	"anthropic/claude-opus-4.1": 1_568, "anthropic/claude-opus-4.5": 1_568, "anthropic/claude-opus-4.6": 1_568,
	"anthropic/claude-sonnet-4.5": 1_568, "anthropic/claude-sonnet-4.6": 1_568, "anthropic/claude-haiku-4.5": 1_568,
	"anthropic/claude-opus-4.7": 4_784, "anthropic/claude-opus-4.8": 4_784,
	"anthropic/claude-opus-5": 4_784, "anthropic/claude-opus-5.5": 4_784,
	"anthropic/claude-sonnet-5": 4_784, "anthropic/claude-sonnet-5.5": 4_784, "anthropic/claude-haiku-5.5": 4_784,
	"anthropic/claude-fable-5": 4_784, "anthropic/claude-fable-5.1": 4_784, "anthropic/claude-fable-5.2": 4_784,

	"google/gemini-3-flash": 2_240, "google/gemini-3-flash-preview": 2_240,
	"google/gemini-3.1-pro-preview": 2_240, "google/gemini-3.1-pro-preview-customtools": 2_240,
	"google/gemini-3.1-flash-lite": 2_240, "google/gemini-3.1-flash-lite-preview": 2_240,
	"google/gemini-3.5-flash": 2_240, "google/gemini-3.5-flash-lite": 2_240, "google/gemini-3.6-flash": 2_240,
	"google/gemini-3.7-flash": 2_240, "google/gemini-3.8-flash": 2_240,
	"google/gemini-4-argon": 2_240, "google/gemini-4-carbon": 2_240, "google/gemini-4-hydrogen": 2_240, "google/gemini-4-neon": 2_240,

	"mistralai/mistral-large-2512": 3_025, "mistralai/mistral-medium-3": 3_025,
	"mistralai/mistral-small-3.2-24b-instruct": 3_025,
	"mistralai/ministral-3b-2512":              3_025, "mistralai/ministral-8b-2512": 3_025, "mistralai/ministral-14b-2512": 3_025,
}

var dated = regexp.MustCompile(`-20\d\d-\d\d-\d\d$`)

// MediaBound is the bound of one part that is not text. known is false when the
// maker publishes no size.
func MediaBound(part models.ContentPartSummary, row ModelRow) (b Bound, known bool) {
	if Kind(part) != "image" {
		return Bound{}, false
	}
	n, ok := imageTokens[exactName(row.ID)]
	return Bound{Tokens: n}, ok
}

// exactName is id without a variant such as :nitro and without a date.
func exactName(id string) string {
	id, _, _ = strings.Cut(id, ":")
	return dated.ReplaceAllString(id, "")
}

// Kind is image, audio, video or file, or "" for a type that names none. The
// media type wins: an image_url part can carry a PDF or a video.
func Kind(part models.ContentPartSummary) string {
	isFile := strings.Contains(part.Type, "file") || strings.Contains(part.Type, "document")
	if media, _, _ := strings.Cut(part.MediaType, "/"); media == "image" && !isFile || media == "audio" || media == "video" {
		return media
	} else if media != "" {
		return "file"
	}
	for _, kind := range [...]string{"image", "audio", "video", "file"} {
		if strings.Contains(part.Type, kind) {
			return kind
		}
	}
	if isFile {
		return "file"
	}
	return ""
}
