package mediabound

import (
	"encoding/json"
	"slices"
	"sort"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func partOf(t *testing.T, part string) models.ContentPartSummary {
	t.Helper()
	parsed := models.Message{Content: json.RawMessage("[" + part + "]")}.ParsedContent()
	if len(parsed.Parts) != 1 {
		t.Fatalf("%s: %d parts", part, len(parsed.Parts))
	}
	return parsed.Parts[0]
}

func TestKindGoesByTheMediaType(t *testing.T) {
	for part, want := range map[string]string{
		`{"type":"image_url","image_url":{"url":"https://a.test/cat"}}`:                                 "image",
		`{"type":"image_url","image_url":{"url":"https://a.test/cat.png?x=b.pdf"}}`:                     "image",
		`{"type":"image_url","image_url":"https://a.test/cat.jpg"}`:                                     "image",
		`{"type":"image_url","image_url":{"url":"https://a.test/a,b.PDF?sig=1"}}`:                       "file",
		`{"type":"image_url","image_url":{"url":"https://a.test/a.mp4"}}`:                               "video",
		`{"type":"image_url","image_url":{"url":"data:image/png;base64,AAAA"}}`:                         "image",
		`{"type":"image_url","image_url":{"url":"data:application\/pdf;base64,AAAA"}}`:                  "file",
		`{"type":"image_url","image_url":{"url":"DATA:Video/mp4;base64,AAAA"}}`:                         "video",
		`{"type":"image_url","image_url":{"url":"data:,AAAA"}}`:                                         "file",
		`{"type":"image_url","image_url":{"detail":"high", "url": "data:application/pdf;base64,AAAA"}}`: "file",
		`{"type":"image_url","image_url":{"x":{"url":"b"},"url":"data:application/pdf;base64,AAAA"}}`:   "file",
		`{"type":"image_url","image_url":"data:video/mp4,AAAA"}`:                                        "video",
		`{"type":"image_url","image_url":{"url":"https://m.YouTube.com/watch?v=a"}}`:                    "video",
		`{"type":"image_url","image_url":{"url":"https://youtu.be/a"}}`:                                 "video",
		`{"type":"image_url","image_url":{"url":"https://notyoutube.com/a"}}`:                           "image",
		`{"type":"image_url","image_url":{"url":"https://a.test/youtube.com/a.png"}}`:                   "image",
		`{"type":"file","file":{"file_data":"data:video/mp4;base64,AA"}}`:                               "video",
		`{"type":"file","file":{"file_data":"data:image/png;base64,AA"}}`:                               "file",
		`{"type":"image","source":{"type":"base64","media_type":"image/png","data":"AA"}}`:              "image",
		`{"type":"file","file":{"file_data":"data:application/pdf;base64,AA"}}`:                         "file",
		`{"type":"input_audio","input_audio":{"data":"AA","format":"wav"}}`:                             "audio",
		`{"type":"video_url","video_url":{"url":"https://a.test/x"}}`:                                   "video",
		`{"type":"document","source":{"type":"url","url":"https://a.test/x"}}`:                          "file",
		`{"type":"something_new","value":1}`:                                                            "",
	} {
		if got := Kind(partOf(t, part)); got != want {
			t.Errorf("%s is %q, want %q", part, got, want)
		}
	}
}

func TestImageSizeGoesByTheExactName(t *testing.T) {
	image := partOf(t, `{"type":"image_url","image_url":{"url":"https://a.test/cat.png"}}`)
	for id, want := range map[string]int{
		"openai/gpt-4o": 1_445, "openai/gpt-4o-2024-11-20": 1_445, "openai/gpt-4o-mini": 48_169,
		"openai/gpt-4o-mini-2024-07-18": 48_169, "openai/gpt-5.5:nitro": 12_001, "anthropic/claude-opus-4.6": 1_568,
		"google/gemini-3.8-flash": 2_240, "anthropic/claude-fable-5.2": 4_784, "google/gemini-4-neon": 2_240,
		"openai/gpt-4-turbo": 1_445, "openai/gpt-4-turbo:batch": 1_445,
		"mistralai/mistral-large-2512": 3_025, "mistralai/mistral-medium-3": 3_025,
		"mistralai/mistral-small-3.2-24b-instruct": 3_025, "mistralai/ministral-8b-2512:batch": 3_025,
		"mistralai/mistral-large-4-0": 0,
		"google/gemini-4-neon-fast":   0, "google/gemini-2.5-pro": 0, "openai/gpt-6-sol": 0, "openai/gpt-5.5-pro": 0, "someone/gpt-4o": 0, "": 0,
	} {
		b, known := MediaBound(image, ModelRow{ID: id})
		if b.Tokens != want || known != (want > 0) {
			t.Errorf("%s: %d, %v; want %d", id, b.Tokens, known, want)
		}
	}
	if _, known := MediaBound(partOf(t, `{"type":"file","file":{"file_id":"f"}}`), ModelRow{ID: "openai/gpt-4o"}); known {
		t.Error("a file has a known size")
	}
}

func TestPDFBound(t *testing.T) {
	for _, tc := range []struct {
		pages int
		row   ModelRow
		want  Bound
	}{
		{120, ModelRow{ID: "anthropic/claude-opus-4.8"}, Bound{Tokens: 120 * 4_568}},
		{2, ModelRow{ID: "openai/gpt-5.5"}, Bound{Tokens: 2 * 15_001}},
		{2, ModelRow{ID: "openai/gpt-4o-mini-2024-07-18"}, Bound{Tokens: 2 * 51_169}},
		{2, ModelRow{ID: "openai/gpt-5"}, Bound{Tokens: 2 * 4_568}}, // its image is smaller than a page's
		{2, ModelRow{ID: "openai/not-in-the-table"}, Bound{Tokens: 2 * 4_568}},
		{120, ModelRow{ID: "deepseek/deepseek-v4-pro", NoFiles: true}, Bound{Tokens: 120 * 4_568, FeeMicros: 264_000}},
		{1_000, ModelRow{ID: "a/b", NoFiles: true}, Bound{Tokens: 1_000 * 4_568, FeeMicros: 2_200_000}},
		{maxPages, ModelRow{ID: "a/b", NoFiles: true}, Bound{Tokens: maxPages * 4_568, FeeMicros: 2_200_000}},
		{0, ModelRow{ID: "a/b", NoFiles: true}, Bound{}},
	} {
		if got := PDFBound(tc.pages, tc.row); got != tc.want {
			t.Errorf("%d pages on %+v: %+v, want %+v", tc.pages, tc.row, got, tc.want)
		}
	}
}

func TestBundledImageModelsWithoutBound(t *testing.T) {
	bundled, _, err := catalog.BundledOpenRouter()
	if err != nil {
		t.Fatalf("BundledOpenRouter: %v", err)
	}
	image := partOf(t, `{"type":"image_url","image_url":{"url":"https://a.test/cat.png"}}`)
	var total int
	var missing []string
	for _, m := range bundled {
		if !slices.Contains(m.InputModalities, "image") {
			continue
		}
		total++
		if _, known := MediaBound(image, ModelRow{ID: m.ID}); !known {
			missing = append(missing, m.ID)
		}
	}
	if total == 0 {
		t.Fatal("bundled OpenRouter catalog reported zero image-capable models")
	}
	for id, n := range imageTokens {
		if n <= 0 {
			t.Errorf("imageTokens[%q] = %d, want > 0", id, n)
		}
	}
	sort.Strings(missing)
	t.Logf("bundled image models: %d total, %d with known bound, %d without a row in imageTokens", total, total-len(missing), len(missing))
	if len(missing) > 0 {
		t.Logf("missing imageTokens rows:\n%s", strings.Join(missing, "\n"))
	}
}
