package requestview

import (
	"context"
	"strings"
	"testing"
)

// What a view leaves out of the chat request is counted by the tokenizer's
// rule for media, in each format; what it reads is not counted twice.
func TestUnreadTokensCountsWhatChatRequestLeavesOut(t *testing.T) {
	data := strings.Repeat("QUJD", 1<<20/4) // 1 MiB: 4,096 tokens at 256 bytes each
	anthropic := func(part string) *View {
		return Anthropic([]byte(`{"model":"m","messages":[{"role":"user","content":[` + part + `]}]}`))
	}
	responses := func(part string) *View {
		return Responses([]byte(`{"model":"m","input":[{"type":"message","role":"user","content":[` + part + `]}]}`))
	}
	gemini := func(part string) *View {
		return Gemini([]byte(`{"contents":[{"role":"user","parts":[`+part+`]}]}`), "m", false)
	}
	for _, tc := range []struct {
		name     string
		view     *View
		min, max int
	}{
		{"messages, text", anthropic(`{"type":"text","text":"hi"}`), 0, 0},
		{"messages, inline image", anthropic(`{"type":"image","source":{"type":"base64","media_type":"image/png","data":"` + data + `"}}`), 0, 0},
		{"messages, image by id", anthropic(`{"type":"image","source":{"type":"file","file_id":"f1"}}`), 765, 765},
		{"messages, inline PDF", anthropic(`{"type":"document","source":{"type":"base64","media_type":"application/pdf","data":"` + data + `"}}`), 4096, 4100},
		{"responses, inline image", responses(`{"type":"input_image","image_url":"data:image/png;base64,` + data + `"}`), 0, 0},
		{"responses, file by id", responses(`{"type":"input_file","file_id":"f1"}`), 765, 765},
		{"responses, audio", responses(`{"type":"input_audio","input_audio":{"format":"wav","data":"` + data + `"}}`), 4096, 4100},
		{"gemini, inline image", gemini(`{"inlineData":{"mimeType":"image/png","data":"` + data + `"}}`), 0, 0},
		{"gemini, inline audio", gemini(`{"inlineData":{"mimeType":"audio/wav","data":"` + data + `"}}`), 4096, 4100},
		{"gemini, video by address", gemini(`{"fileData":{"mimeType":"video/mp4","fileUri":"https://files.example/v"}}`), 765, 765},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if _, reason := tc.view.ChatRequest(context.Background()); reason != "" {
				t.Fatalf("not read: %s", reason)
			}
			if got := tc.view.UnreadTokens(); got < tc.min || got > tc.max {
				t.Errorf("UnreadTokens() = %d, want %d to %d", got, tc.min, tc.max)
			}
		})
	}
}

func TestGeminiCandidateCountIsTheRequestsN(t *testing.T) {
	v := Gemini([]byte(`{"contents":[{"role":"user","parts":[{"text":"hi"}]}],"generationConfig":{"candidateCount":3}}`), "m", false)
	if req, _ := v.ChatRequest(context.Background()); req == nil || req.N == nil || *req.N != 3 {
		t.Errorf("request = %+v, want n 3", req)
	}
}
