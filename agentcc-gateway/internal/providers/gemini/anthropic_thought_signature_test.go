package gemini

import (
	"context"
	"encoding/json"
	"regexp"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	anthropicwire "github.com/futureagi/agentcc-gateway/internal/translation/anthropic"
)

// Gemini 3 returns a thoughtSignature on a function-call part and rejects the
// next turn unless it is sent back on that part. A client of the Anthropic
// Messages route only echoes the tool_use id, so the signature rides on the id,
// which must stay inside the characters an Anthropic tool_use id may hold. All
// data here is synthetic.

// A canonical padded base64 value holding every character class, including "+"
// and "/" which a client may rewrite.
const thoughtSig = "Zm9v+/8Y/+9h/w=="

var anthropicToolUseID = regexp.MustCompile(`^[a-zA-Z0-9_-]+$`)

func functionCallResponse(signature string) *geminiResponse {
	return &geminiResponse{Candidates: []geminiCandidate{{
		Content: geminiContent{Role: "model", Parts: []geminiPart{{
			ThoughtSignature: signature,
			FunctionCall:     &geminiFunctionCall{Name: "get_weather", Args: json.RawMessage(`{"city":"Paris"}`)},
		}}},
		FinishReason: "STOP",
	}}}
}

type wireBlock struct {
	Type string `json:"type"`
	ID   string `json:"id"`
	Text string `json:"text"`
}

// anthropicToolUseFromResponse converts a Gemini reply as /v1/messages returns it
// and reports the tool_use id the client receives.
func anthropicToolUseFromResponse(t *testing.T, resp *geminiResponse, stream bool) string {
	t.Helper()
	if !stream {
		body, err := anthropicwire.New().ResponseFromCanonical(translateResponse(resp, "gemini-3-pro"))
		if err != nil {
			t.Fatal(err)
		}
		var out struct {
			Content []wireBlock `json:"content"`
		}
		if err := json.Unmarshal(body, &out); err != nil {
			t.Fatal(err)
		}
		return onlyToolUse(t, out.Content)
	}
	data, err := json.Marshal(resp)
	if err != nil {
		t.Fatal(err)
	}
	chunk, err := newStreamState("gemini-3-pro").parseStreamData(string(data))
	if err != nil {
		t.Fatal(err)
	}
	finish := "tool_calls"
	chunks := make(chan models.StreamChunk, 2)
	chunks <- *chunk
	chunks <- models.StreamChunk{Choices: []models.StreamChoice{{FinishReason: &finish}}}
	close(chunks)
	events, errs := anthropicwire.New().StreamEventsFromCanonical(context.Background(), chunks)
	var blocks []wireBlock
	for frame := range events {
		for _, line := range strings.Split(string(frame), "\n") {
			payload, ok := strings.CutPrefix(line, "data: ")
			if !ok {
				continue
			}
			var event struct {
				Type         string    `json:"type"`
				ContentBlock wireBlock `json:"content_block"`
			}
			if json.Unmarshal([]byte(payload), &event) == nil && event.Type == "content_block_start" {
				blocks = append(blocks, event.ContentBlock)
			}
		}
	}
	if err := <-errs; err != nil {
		t.Fatal(err)
	}
	return onlyToolUse(t, blocks)
}

// onlyToolUse requires the reply to hold exactly one tool_use block and nothing
// visible, and returns its id.
func onlyToolUse(t *testing.T, blocks []wireBlock) string {
	t.Helper()
	if len(blocks) != 1 || blocks[0].Type != "tool_use" || blocks[0].Text != "" {
		t.Fatalf("content = %+v, want exactly one tool_use block and no text", blocks)
	}
	return blocks[0].ID
}

// nextAnthropicRequest is the client's follow-up: the tool_use it was given,
// echoed back, and the tool_result.
func nextAnthropicRequest(id string) []byte {
	return []byte(`{"model":"gemini-3-pro","max_tokens":64,"messages":[
		{"role":"user","content":"Weather in Paris?"},
		{"role":"assistant","content":[{"type":"tool_use","id":"` + id + `","name":"get_weather","input":{"city":"Paris"}}]},
		{"role":"user","content":[{"type":"tool_result","tool_use_id":"` + id + `","content":"sunny"}]}]}`)
}

func geminiCallParts(t *testing.T, body []byte) (calls []*geminiPart, responseNames []string) {
	t.Helper()
	canonical, _, err := anthropicwire.New().RequestToCanonical(body)
	if err != nil {
		t.Fatal(err)
	}
	gr, _ := translateRequest(canonical)
	for _, content := range gr.Contents {
		for i := range content.Parts {
			if content.Parts[i].FunctionCall != nil {
				calls = append(calls, &content.Parts[i])
			}
			if content.Parts[i].FunctionResponse != nil {
				responseNames = append(responseNames, content.Parts[i].FunctionResponse.Name)
			}
		}
	}
	return calls, responseNames
}

func TestAnthropicSurfaceCarriesGeminiThoughtSignature(t *testing.T) {
	for _, stream := range []bool{false, true} {
		name := "chat"
		if stream {
			name = "stream"
		}
		t.Run(name, func(t *testing.T) {
			id := anthropicToolUseFromResponse(t, functionCallResponse(thoughtSig), stream)
			if !anthropicToolUseID.MatchString(id) {
				t.Fatalf("tool_use id %q has characters an Anthropic tool_use id may not hold", id)
			}
			calls, names := geminiCallParts(t, nextAnthropicRequest(id))
			if len(calls) != 1 || calls[0].ThoughtSignature != thoughtSig {
				t.Fatalf("function call parts = %+v, want one carrying thoughtSignature %q", calls, thoughtSig)
			}
			if calls[0].FunctionCall.Name != "get_weather" {
				t.Errorf("function call name = %q, want get_weather", calls[0].FunctionCall.Name)
			}
			if len(names) != 1 || names[0] != "get_weather" {
				t.Errorf("functionResponse names = %v, want [get_weather]", names)
			}
		})
	}
}

func TestAnthropicSurfaceWithoutSignatureIsUnchanged(t *testing.T) {
	plain := regexp.MustCompile(`^call_[0-9a-f]{16}$`)
	for _, stream := range []bool{false, true} {
		name := "chat"
		if stream {
			name = "stream"
		}
		t.Run(name, func(t *testing.T) {
			id := anthropicToolUseFromResponse(t, functionCallResponse(""), stream)
			if !plain.MatchString(id) {
				t.Fatalf("tool_use id %q, want a plain call_<hex> id", id)
			}
			calls, names := geminiCallParts(t, nextAnthropicRequest(id))
			// No signature is invented: the first call carries only Google's
			// documented skip sentinel, which Gemini 3+ requires there.
			if len(calls) != 1 || calls[0].ThoughtSignature != dummyThoughtSignature {
				t.Fatalf("function call parts = %+v, want one with only the %q sentinel", calls, dummyThoughtSignature)
			}
			if len(names) != 1 || names[0] != "get_weather" {
				t.Errorf("functionResponse names = %v, want [get_weather]", names)
			}
		})
	}
}

// A target that is not Gemini never reads the signature: the id reaches it as an
// opaque string, unchanged, and carries nothing but the id characters.
func TestAnthropicSurfaceSignatureIdIsOpaqueToOtherTargets(t *testing.T) {
	id := anthropicToolUseFromResponse(t, functionCallResponse(thoughtSig), false)
	body := strings.Replace(string(nextAnthropicRequest(id)), "gemini-3-pro", "gpt-4o", 1)
	canonical, _, err := anthropicwire.New().RequestToCanonical([]byte(body))
	if err != nil {
		t.Fatal(err)
	}
	var seenCall, seenResult bool
	for _, m := range canonical.Messages {
		for _, tc := range m.ToolCalls {
			seenCall = true
			if tc.ID != id {
				t.Errorf("assistant tool call id = %q, want %q unchanged", tc.ID, id)
			}
		}
		if m.Role == "tool" {
			seenResult = true
			if m.ToolCallID != id {
				t.Errorf("tool message id = %q, want %q unchanged", m.ToolCallID, id)
			}
		}
	}
	if !seenCall || !seenResult {
		t.Fatalf("canonical messages lost the tool turn: %+v", canonical.Messages)
	}
}

func TestToolCallIDSignatureForms(t *testing.T) {
	const id = "call_0123456789abcdef"
	for _, tc := range []struct {
		name       string
		signature  string
		wantLegacy bool
	}{
		{"padded base64 with + and /", thoughtSig, false},
		{"base64 without padding", "Zm9vYmFy", false},
		{"unpadded length", "Zm9vYg", true},
		{"not base64", "sig with spaces:and/colons", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			packed := packToolCallID(id, tc.signature)
			if got := toolCallIDSignature(packed); got != tc.signature {
				t.Errorf("signature = %q, want %q (packed %q)", got, tc.signature, packed)
			}
			if got := toolCallIDName(packed); got != id {
				t.Errorf("name = %q, want %q", got, id)
			}
			if legacy := strings.Contains(packed, toolCallIDDelim); legacy != tc.wantLegacy {
				t.Errorf("legacy form = %v, want %v (packed %q)", legacy, tc.wantLegacy, packed)
			}
			if !tc.wantLegacy && !anthropicToolUseID.MatchString(packed) {
				t.Errorf("packed id %q is not an Anthropic-safe id", packed)
			}
		})
	}
	if got := packToolCallID(id, ""); got != id {
		t.Errorf("no signature: id = %q, want unchanged", got)
	}
	// A caller's own id is never read as a signature carrier.
	if got := toolCallIDSignature("toolu_01-sig-abcd"); got != "" {
		t.Errorf("foreign id read as signature carrier: %q", got)
	}
}

// Routing reads both id forms this adapter writes as signed (the eligibility
// tool_history rule uses the "-sig-" id pinned here), and no other id.
func TestPackToolCallIDFormIsSigned(t *testing.T) {
	const id = "call_0123456789abcdef"
	safe := packToolCallID(id, "Zm9vYmFy")
	if safe != "call_0123456789abcdef-sig-Zm9vYmFy" {
		t.Fatalf("packed id = %q, want the id routing's tool_history test uses", safe)
	}
	legacy := packToolCallID(id, "sig with spaces:and/colons")
	for _, signed := range []string{safe, legacy, id + toolCallIDDelim + thoughtSig} {
		if !IsSignedToolCallID(signed) {
			t.Errorf("IsSignedToolCallID(%q) = false, want true", signed)
		}
	}
	for _, unsigned := range []string{id, "toolu_01-sig-abcd", "call_weather", id + toolCallIDDelim} {
		if IsSignedToolCallID(unsigned) {
			t.Errorf("IsSignedToolCallID(%q) = true, want false", unsigned)
		}
	}
}

// Ids written before the id form changed are still read.
func TestLegacyToolCallIDStillCarriesSignature(t *testing.T) {
	legacy := "call_0123456789abcdef" + toolCallIDDelim + thoughtSig
	if got := toolCallIDSignature(legacy); got != thoughtSig {
		t.Errorf("signature = %q, want %q", got, thoughtSig)
	}
	if got := toolCallIDName(legacy); got != "call_0123456789abcdef" {
		t.Errorf("name = %q, want the id stem", got)
	}
}
