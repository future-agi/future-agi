package admission

import (
	"encoding/base64"
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/billing/mediabound"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func boundOf(t *testing.T, content string, est Estimate) Estimate {
	t.Helper()
	rc := models.AcquireRequestContext()
	t.Cleanup(rc.Release)
	rc.Request = &models.ChatCompletionRequest{Model: "test-model", Messages: []models.Message{{Role: "user", Content: json.RawMessage(content)}}}
	prices := func(string, string, string) (models.PriceCard, bool) {
		return models.PriceCard{Prompt: 1e-6, Completion: 1e-6, Source: models.PriceSourceCatalog}, true
	}
	return CreditBound(rc, "test", mediabound.ModelRow{ID: "test-model"}, prices, 0)(est, 100)
}

// A call without an answer was charged at most what it held. A larger hold does
// not lift that.
func TestLargerHoldKeepsTheChargeOfACallWithoutAnAnswer(t *testing.T) {
	more, less := int64(500), int64(50)
	for _, tc := range []struct {
		unanswered *int64
		want       int64
	}{{nil, 100}, {&less, 50}, {&more, 100}} {
		got := boundOf(t, `"hi"`, Estimate{Micros: 100, UnansweredMicros: tc.unanswered, Priced: true})
		if got.Micros <= 100 || got.UnansweredMicros == nil || *got.UnansweredMicros != tc.want {
			t.Errorf("%+v, want a larger hold and a charge of %d", got, tc.want)
		}
	}
}

// The text of a part that the gateway does not know can reach the model as it is.
func TestPartOfAnUnknownTypeCountsAtLeastItsBytes(t *testing.T) {
	const size = 2 * unknownFileTokens
	part := `[{"type":"something_new","value":"` + strings.Repeat("7", size) + `"}]`
	if got := boundOf(t, part, Estimate{Micros: 1, Priced: true}); got.Micros < size {
		t.Errorf("held for %d tokens, want at least the %d of its text", got.Micros, size)
	}
}

// onePage is the base64 of a PDF with one page and size bytes.
func onePage(size int) string {
	return onePageWithPrefix("", size)
}

func onePageWithPrefix(prefix string, size int) string {
	const start, end = "%PDF-1.7\n1 0 obj\n<</Type/Page>>\nendobj\n%", "\nstartxref\n9\n%%EOF"
	return base64.StdEncoding.EncodeToString([]byte(prefix + start + strings.Repeat("x", size-len(prefix)-len(start+end)) + end))
}

// A file is held by its size only when the part carries the file and nothing
// else that names one.
func TestFileInsideTheRequestIsHeldByItsSize(t *testing.T) {
	const all = unknownFileTokens
	b64 := func(start string, size int) string {
		return base64.StdEncoding.EncodeToString([]byte(start + strings.Repeat("x", size-len(start))))
	}
	small, large := onePage(9_000), onePage(400_000)
	for _, tc := range []struct {
		name, part string
		want       int
	}{
		{"data", `{"type":"file","file":{"filename":"a.pdf","file_data":"data:application/pdf;base64,` + small + `"}}`, 4 * mediabound.PageTokens},
		{"data, then the name", `{"type":"file","file":{"file_data":"data:application/pdf;base64,` + small + `","filename":"\u00e9 \"1\".pdf"}}`, 4 * mediabound.PageTokens},
		{"escaped slashes", `{"type":"file","file":{"file_data":"data:application\/pdf;base64,` + small + `"}}`, 4 * mediabound.PageTokens},
		{"data without a prefix", `{"type":"file","file":{"file_data":"` + small + `"}}`, 4 * mediabound.PageTokens},
		{"a document", `{"type":"document","source":{"type":"base64","media_type":"application/pdf","data":"` + small + `"},"cache_control":{"type":"ephemeral"}}`, 4 * mediabound.PageTokens},
		{"as an image_url", `{"type":"image_url","image_url":{"url":"data:application/pdf;base64,` + small + `"}}`, 4 * mediabound.PageTokens},
		{"a large one", `{"type":"file","file":{"file_data":"data:application/pdf;base64,` + large + `"}}`, all},
		{"text", `{"type":"file","file":{"file_data":"data:text/csv;base64,` + b64("a,b", 3_000) + `"}}`, 3_000},
		{"text that starts like a PDF", `{"type":"file","file":{"file_data":"data:text/plain;base64,` + small + `"}}`, 9_000},
		{"plain text that starts like a PDF", `{"type":"document","source":{"type":"text","media_type":"text/plain","data":"JVBERi` + strings.Repeat("7", 9_000) + `"}}`, 9_006},
		{"a format beside the data", `{"type":"file","file":{"file_data":"data:application/pdf;base64,` + small + `","format":"application/pdf"}}`, 4 * mediabound.PageTokens},
		{"a data URL of text with a PDF label", `{"type":"document","source":{"type":"base64","media_type":"application/pdf","data":"data:text/csv;base64,` + small + `"}}`, 9_000},
		{"a data URL of text with a PDF format", `{"type":"file","file":{"format":"application/pdf","file_data":"data:text/csv;base64,` + small + `"}}`, 9_000},
		{"a data URL of a PDF with its label", `{"type":"file","file":{"format":"application/pdf","file_data":"data:application/pdf;base64,` + small + `"}}`, 4 * mediabound.PageTokens},
		{"JSON that starts like a PDF", `{"type":"file","file":{"file_data":"data:application/json;base64,` + small + `"}}`, 9_000},
		{"long JSON", `{"type":"file","file":{"file_data":"data:application/json;base64,` + b64("{", 300_000) + `"}}`, 300_000},
		{"XML by its label", `{"type":"document","source":{"type":"base64","media_type":"application/xml","data":"` + b64("<a>", 9_000) + `"}}`, 12_000},
		{"a PDF under another type", `{"type":"file","file":{"file_data":"data:application/octet-stream;base64,` + small + `"}}`, all},
		{"a PDF without a type", `{"type":"file","file":{"file_data":"data:;base64,` + small + `"}}`, 4 * mediabound.PageTokens},
		{"a PDF without a type, with a text media_type", `{"type":"file","file":{"media_type":"text/plain","file_data":"data:;base64,` + small + `"}}`, 4 * mediabound.PageTokens},
		{"a PDF without a type, with a text type", `{"type":"file","file":{"type":"text","file_data":"data:;base64,` + small + `"}}`, 4 * mediabound.PageTokens},
		{"a PDF without a type, with an escaped comma", `{"type":"file","file":{"file_data":"data:;base64\u002c` + small + `"}}`, 4 * mediabound.PageTokens},
		{"a large PDF without a type, with an escaped comma", `{"type":"file","file":{"media_type":"text/plain","file_data":"data:;base64\u002c` + b64("%PDF-1.4\n", 99_999) + `"}}`, 40 * mediabound.PageTokens},
		{"a PDF without a type, with a leading byte", `{"type":"file","file":{"file_data":"data:;base64,` + onePageWithPrefix(" ", 9_000) + `"}}`, 4 * mediabound.PageTokens},
		{"a PDF without a type, with its label", `{"type":"file","file":{"file_data":"data:;base64,` + small + `","format":"application/pdf"}}`, 4 * mediabound.PageTokens},
		{"text without a type, in base64", `{"type":"file","file":{"file_data":"data:;base64,` + b64("a", 300_000) + `"}}`, 300_000},
		{"text without a type", `{"type":"file","file":{"file_data":"data:,` + strings.Repeat("7", 3_000) + `"}}`, 3_000},
		{"text as it is", `{"type":"file","file":{"file_data":"data:text/plain,` + strings.Repeat("7", 3_000) + `"}}`, 3_000},
		{"text above 50 pages", `{"type":"file","file":{"file_data":"data:text/plain;base64,` + b64("a", 300_000) + `"}}`, 300_000},

		{"a link", `{"type":"file","file":{"filename":"a.pdf","file_data":"https://a.test/a.pdf"}}`, all},
		{"a file id", `{"type":"file","file":{"file_id":"file-1"}}`, all},
		{"data and a file id", `{"type":"file","file":{"file_data":"data:application/pdf;base64,` + small + `","file_id":"file-1"}}`, all},
		{"a file id and data", `{"type":"file","file":{"file_id":"file-1","file_data":"data:application/pdf;base64,` + small + `"}}`, all},
		{"a file id beside the file", `{"type":"file","file_id":"file-1","file":{"file_data":"` + small + `"}}`, all},
		{"data and a link", `{"type":"document","source":{"type":"base64","data":"` + small + `","url":"https://a.test/a.pdf"}}`, all},
		{"data twice", `{"type":"file","file":{"file_data":"` + large + `","file_data":"` + small + `"}}`, all},
		{"two files", `{"type":"file","file":{"file_data":"` + small + `"},"source":{"data":"` + large + `"}}`, all},
		{"an Office file", `{"type":"file","file":{"file_data":"data:application/vnd.openxmlformats-officedocument.wordprocessingml.document;base64,` + b64("PK\x03\x04", 9_000) + `"}}`, all},
		{"a PDF in name only", `{"type":"file","file":{"file_data":"data:application/pdf;base64,` + b64("PK\x03\x04", 9_000) + `"}}`, all},
		{"no data", `{"type":"file","file":{"file_data":""}}`, all},
		{"no file", `{"type":"file"}`, all},
	} {
		req := &models.ChatCompletionRequest{Messages: []models.Message{{Role: "user", Content: json.RawMessage("[" + tc.part + "]")}}}
		none := &models.ChatCompletionRequest{Messages: []models.Message{{Role: "user", Content: json.RawMessage("[]")}}}
		row := mediabound.ModelRow{ID: "test-model"}
		size, empty := mostPrompt(req, row, CountPDFs(&models.BillingState{})), mostPrompt(none, row, nil)
		if got := size.text + size.audio - empty.text; got < tc.want || got > tc.want+3 {
			t.Errorf("%s: %d tokens, want %d", tc.name, got, tc.want)
		}
	}
}

// Only a document is sure to be billed as text.
func TestFileThatCanCarrySoundIsPricedAsAudio(t *testing.T) {
	large := strings.Repeat("A", 100_000)
	for part, audio := range map[string]bool{
		`{"type":"file","file":{"file_data":"data:audio/mp3;base64,AAAA"}}`:                true,
		`{"type":"file","file":{"file_data":"data:Video\/mp4;base64,` + large + `"}}`:      true,
		`{"type":"file","file":{"file_id":"https://a.test/x","format":"video/mp4"}}`:       true,
		`{"type":"file","file":{"file_data":"https://a.test/a.mp4"}}`:                      true,
		`{"type":"file","file":{"file_id":"https://youtu.be/a"}}`:                          true,
		`{"type":"file","file":{"file_data":"https://a.test/x"}}`:                          true,
		`{"type":"file","file":{"file_data":"data:application/vnd.ms-asf;base64,AAAA"}}`:   true,
		`{"type":"file","file":{"file_id":"file-1"}}`:                                      true,
		`{"type":"file","file":{"file_id":"a.pdf","format":"audio/wav"}}`:                  true,
		`{"type":"file","file":{"file_data":"` + large + `"}}`:                             true,
		`{"type":"file","file":{"file_data":"data:application/octet-stream;base64,AAAA"}}`: true,
		`{"type":"file"}`:          true,
		`{"type":"something_new"}`: true,
		`{"type":"file","file":{"file_data":"https://a.test/a.pdf"}}`:                                          false,
		`{"type":"file","file":{"file_id":"https://a.test/x","format":"application/pdf"}}`:                     false,
		`{"type":"file","file":{"file_data":"data:application/pdf;base64,AAAA"}}`:                              false,
		`{"type":"file","file":{"file_data":"data:image/png;base64,AAAA"}}`:                                    false,
		`{"type":"document","source":{"type":"base64","media_type":"application/pdf","data":"` + large + `"}}`: false,
		`{"type":"document","source":{"type":"url","url":"https://a.test/a.docx?x=1"}}`:                        false,
		`{"type":"image_url","image_url":{"url":"https://a.test/a.pdf"}}`:                                      false,
		`{"type":"file","file":{"file_data":"data:application/vnd.ms-excel;base64,AAAA"}}`:                     false,
		`{"type":"file","file":{"file_id":"https://a.test/x","format":"application/json"}}`:                    false,
	} {
		req := &models.ChatCompletionRequest{Messages: []models.Message{{Role: "user", Content: json.RawMessage("[" + part + "]")}}}
		if got := mostPrompt(req, mediabound.ModelRow{ID: "test-model"}, nil); got.audio+got.text < unknownFileTokens || (got.audio > 0) != audio {
			t.Errorf("%.120s: %+v, want audio %v", part, got, audio)
		}
	}
}

// An inclusive price has its own bound, also when only one endpoint has it.
func TestInclusivePriceKeepsItsEstimate(t *testing.T) {
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Request = &models.ChatCompletionRequest{Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}}
	for _, card := range []models.PriceCard{{Prompt: 1}, {Prompt: 1, Inclusive: &models.InclusivePrice{}}} {
		rc.Billing.EndpointSet = append(rc.Billing.EndpointSet, models.EndpointRef{Price: card})
	}
	est := Estimate{Micros: 1, Priced: true}
	if got := CreditBound(rc, "test", mediabound.ModelRow{}, nil, 0)(est, 100); got.Micros != 1 || got.UnansweredMicros != nil {
		t.Errorf("%+v, want the estimate", got)
	}
}

func TestProviderToolsetOverheadInCreditBound(t *testing.T) {
	fnReq := &models.ChatCompletionRequest{
		Model:    "test-model",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
		Tools:    []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "ping"}}},
	}
	if got := toolOverheadTokens(fnReq); got != toolTokens {
		t.Fatalf("function tool overhead = %d, want %d", got, toolTokens)
	}

	cases := []struct {
		name      string
		tools     []models.Tool
		wantExtra int
	}{
		{
			name:      "computer toolset",
			tools:     []models.Tool{{Type: "computer_20250124", Raw: json.RawMessage(`{"type":"computer_20250124","name":"computer"}`)}},
			wantExtra: computerToolsetTokens,
		},
		{
			name:      "browser toolset",
			tools:     []models.Tool{{Type: "browser_20250124", Raw: json.RawMessage(`{"type":"browser_20250124","name":"browser"}`)}},
			wantExtra: browserToolsetTokens,
		},
		{
			name: "computer and browser toolsets",
			tools: []models.Tool{
				{Type: "computer_20250124", Raw: json.RawMessage(`{"type":"computer_20250124","name":"computer"}`)},
				{Type: "browser_20250124", Raw: json.RawMessage(`{"type":"browser_20250124","name":"browser"}`)},
			},
			wantExtra: computerToolsetTokens + browserToolsetTokens,
		},
	}

	baseHold := boundOf(t, `"hi"`, Estimate{Micros: 1, Priced: true}).Micros
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Request = &models.ChatCompletionRequest{
				Model:    "test-model",
				Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
				Tools:    tc.tools,
			}
			prices := func(string, string, string) (models.PriceCard, bool) {
				return models.PriceCard{Prompt: 1e-6, Completion: 1e-6, Source: models.PriceSourceCatalog}, true
			}
			got := CreditBound(rc, "test", mediabound.ModelRow{ID: "test-model"}, prices, 0)(Estimate{Micros: 1, Priced: true}, 100)
			if got.Micros < baseHold+int64(toolTokens+tc.wantExtra) {
				t.Fatalf("hold = %d micros, want at least %d (base %d + tool %d + extra %d)",
					got.Micros, baseHold+int64(toolTokens+tc.wantExtra), baseHold, toolTokens, tc.wantExtra)
			}
		})
	}
}
