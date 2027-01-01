package tokenizer

import (
	"encoding/base64"
	"encoding/json"
	"fmt"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestEstimateTokens_SingleMessage(t *testing.T) {
	content, _ := json.Marshal("Hello, how are you?")
	messages := []models.Message{
		{Role: "user", Content: content},
	}

	tokens := EstimateTokens(messages)

	// Should be > 0 and reasonable.
	if tokens <= 0 {
		t.Errorf("EstimateTokens returned %d, want > 0", tokens)
	}
	// "Hello, how are you?" is 5 words. ~6.5 word tokens + 3 msg overhead + 1 role + 3 reply = ~13-14 tokens.
	// The actual cl100k_base count is ~7 tokens, but our estimator adds overhead.
	if tokens > 30 {
		t.Errorf("EstimateTokens returned %d, seems too high for a short message", tokens)
	}
}

func TestEstimateTokens_MultipleMessages(t *testing.T) {
	systemContent, _ := json.Marshal("You are a helpful assistant.")
	userContent, _ := json.Marshal("What is the capital of France?")
	messages := []models.Message{
		{Role: "system", Content: systemContent},
		{Role: "user", Content: userContent},
	}

	tokens := EstimateTokens(messages)

	if tokens <= 0 {
		t.Errorf("EstimateTokens returned %d, want > 0", tokens)
	}
	// Two messages, each with ~6-7 content tokens + overhead = ~25-30 total.
	if tokens > 50 {
		t.Errorf("EstimateTokens returned %d, seems too high", tokens)
	}
}

func TestEstimateTokens_EmptyMessages(t *testing.T) {
	messages := []models.Message{}

	tokens := EstimateTokens(messages)

	// Should be 3 (reply primer only).
	if tokens != 3 {
		t.Errorf("EstimateTokens with empty messages = %d, want 3", tokens)
	}
}

func TestEstimateTokens_LongContent(t *testing.T) {
	// ~500 words of content.
	long := ""
	for i := 0; i < 500; i++ {
		long += "word "
	}
	content, _ := json.Marshal(long)
	messages := []models.Message{
		{Role: "user", Content: content},
	}

	tokens := EstimateTokens(messages)

	// 500 words * 1.3 tokens/word = ~650 content tokens + overhead.
	if tokens < 500 {
		t.Errorf("EstimateTokens returned %d for 500 words, want >= 500", tokens)
	}
	if tokens > 900 {
		t.Errorf("EstimateTokens returned %d for 500 words, seems too high", tokens)
	}
}

func TestEstimateTokens_WithToolCalls(t *testing.T) {
	content, _ := json.Marshal("Use the weather tool")
	messages := []models.Message{
		{Role: "user", Content: content},
		{
			Role:    "assistant",
			Content: nil,
			ToolCalls: []models.ToolCall{
				{
					ID:   "call_1",
					Type: "function",
					Function: models.FunctionCall{
						Name:      "get_weather",
						Arguments: `{"location": "San Francisco"}`,
					},
				},
			},
		},
	}

	tokens := EstimateTokens(messages)

	if tokens <= 0 {
		t.Errorf("EstimateTokens returned %d, want > 0", tokens)
	}
}

func TestEstimateTokens_WithName(t *testing.T) {
	content, _ := json.Marshal("Hello")
	messages := []models.Message{
		{Role: "user", Content: content, Name: "alice"},
	}

	tokensWithName := EstimateTokens(messages)

	messages2 := []models.Message{
		{Role: "user", Content: content},
	}

	tokensWithout := EstimateTokens(messages2)

	// With name should be slightly more.
	if tokensWithName <= tokensWithout {
		t.Errorf("tokens with name (%d) should be > tokens without (%d)", tokensWithName, tokensWithout)
	}
}

func TestEstimateStringTokens(t *testing.T) {
	tests := []struct {
		input    string
		minToken int
		maxToken int
	}{
		{"", 0, 0},
		{"hello", 1, 3},
		{"Hello, how are you today?", 5, 10},
		{"a", 1, 1},
	}

	for _, tt := range tests {
		tokens := estimateStringTokens(tt.input)
		if tokens < tt.minToken || tokens > tt.maxToken {
			t.Errorf("estimateStringTokens(%q) = %d, want [%d, %d]", tt.input, tokens, tt.minToken, tt.maxToken)
		}
	}
}

func TestEstimateDenseTokens(t *testing.T) {
	// Ordinary English counts the same in both.
	for text, want := range map[string]int{"hello world": 3, "hi": 1, "internationalization": 5} {
		if got, dense := estimateStringTokens(text), estimateDenseStringTokens(text); got != want || dense != want {
			t.Fatalf("%s = %d, dense %d, want %d", text, got, dense, want)
		}
	}

	// Dense text estimates substantially above the ~4 chars/token heuristic in
	// EstimateDenseTokens, and stays at it in EstimateTokens.
	var jsonItems []map[string]any
	for i := 0; i < 40; i++ {
		jsonItems = append(jsonItems, map[string]any{"id": i, "val": float64(i)*12345.678 + 0.5})
	}
	jsonBytes, _ := json.Marshal(jsonItems)

	hexWords := make([]string, 250)
	for i := range hexWords {
		hexWords[i] = fmt.Sprintf("%08x", uint32(i*2654435761+0x1234abcd))
	}
	hexText := strings.Join(hexWords, " ")

	raw := make([]byte, 512)
	for i := range raw {
		raw[i] = byte(i * 37)
	}
	b64Text := base64.StdEncoding.EncodeToString(raw)

	cjkText := strings.Repeat("你好世界测试文本", 30)

	for _, tc := range []struct {
		name     string
		input    string
		minRatio float64
	}{
		{name: "json with numbers", input: string(jsonBytes), minRatio: 2.0},
		{name: "random hex words", input: hexText, minRatio: 2.3},
		{name: "base64", input: b64Text, minRatio: 2.4},
		{name: "chinese", input: cjkText, minRatio: 1.8},
	} {
		t.Run(tc.name, func(t *testing.T) {
			baseline := (len(tc.input) + 3) / 4
			content, _ := json.Marshal(tc.input)
			message := []models.Message{{Role: "user", Content: content}}
			const overhead = 3 + 1 + 3 // the message, its role and the reply primer
			if got := EstimateTokens(message) - overhead; got != max(baseline, len(strings.Fields(tc.input))*13/10) {
				t.Errorf("%s: got %d tokens, want one for four characters (%d)", tc.name, got, baseline)
			}
			got := EstimateDenseTokens(message) - overhead
			ratio := float64(got) / float64(baseline)
			if ratio < tc.minRatio {
				t.Fatalf("%s: got %d tokens (%.2fx of len/4=%d), want >= %.2fx", tc.name, got, ratio, baseline, tc.minRatio)
			}
		})
	}
}

func TestEstimateTokens_CountsTheLegacyFunctionCallAsAToolCall(t *testing.T) {
	call := models.FunctionCall{Name: "get_weather", Arguments: `{"location": "San Francisco"}`}
	legacy := EstimateTokens([]models.Message{{Role: "assistant", FunctionCall: &call}})
	tools := EstimateTokens([]models.Message{{Role: "assistant", ToolCalls: []models.ToolCall{{ID: "call_1", Type: "function", Function: call}}}})
	if none := EstimateTokens([]models.Message{{Role: "assistant"}}); legacy != tools || legacy <= none {
		t.Errorf("function_call %d tokens, tool_calls %d, no call %d; want the first two equal and above the last", legacy, tools, none)
	}
}
