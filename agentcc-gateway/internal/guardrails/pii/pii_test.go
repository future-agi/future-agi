package pii

import (
	"context"
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func makeInput(content string) *guardrails.CheckInput {
	raw, _ := json.Marshal(content)
	return &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{
			Model: "gpt-4o",
			Messages: []models.Message{
				{Role: "user", Content: raw},
			},
		},
		Metadata: map[string]string{},
	}
}

func makeResponseInput(content string) *guardrails.CheckInput {
	raw, _ := json.Marshal(content)
	return &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{Model: "gpt-4o"},
		Response: &models.ChatCompletionResponse{
			Choices: []models.Choice{
				{Message: models.Message{Role: "assistant", Content: raw}},
			},
		},
		Metadata: map[string]string{},
	}
}

// --- Entity Detection Tests ---

func TestDetect_Email(t *testing.T) {
	g := New(nil)
	r := g.Check(context.Background(), makeInput("Contact me at alice@example.com please"))
	if r.Pass {
		t.Fatal("expected PII detection for email")
	}
	assertEntityFound(t, r, "email")
}

func TestDetect_Email_Negative(t *testing.T) {
	g := New(map[string]interface{}{"entities": []interface{}{"email"}})
	r := g.Check(context.Background(), makeInput("No email here, just text"))
	if !r.Pass {
		t.Fatal("expected no PII detection")
	}
}

func TestDetect_Phone(t *testing.T) {
	tests := []string{
		"Call me at (555) 123-4567",
		"Phone: +1-555-123-4567",
		"Reach me at 555.123.4567",
	}
	g := New(map[string]interface{}{"entities": []interface{}{"phone"}})
	for _, text := range tests {
		r := g.Check(context.Background(), makeInput(text))
		if r.Pass {
			t.Errorf("expected phone detection for %q", text)
		}
	}
}

func TestDetect_SSN(t *testing.T) {
	g := New(map[string]interface{}{"entities": []interface{}{"ssn"}})
	r := g.Check(context.Background(), makeInput("My SSN is 123-45-6789"))
	if r.Pass {
		t.Fatal("expected SSN detection")
	}
	assertEntityFound(t, r, "ssn")
}

func TestDetect_SSN_Invalid(t *testing.T) {
	g := New(map[string]interface{}{"entities": []interface{}{"ssn"}})
	// SSNs starting with 000 or 666 are invalid.
	r := g.Check(context.Background(), makeInput("Invalid SSN: 000-12-3456"))
	if !r.Pass {
		t.Fatal("expected no SSN detection for 000-xx-xxxx")
	}
}

func TestDetect_CreditCard(t *testing.T) {
	tests := []string{
		"Visa: 4111-1111-1111-1111",
		"MC: 5100 1234 5678 9012",
		"Amex: 3782 822463 10005",
	}
	g := New(map[string]interface{}{"entities": []interface{}{"credit_card"}})
	for _, text := range tests {
		r := g.Check(context.Background(), makeInput(text))
		if r.Pass {
			t.Errorf("expected credit card detection for %q", text)
		}
	}
}

func TestDetect_IPv4(t *testing.T) {
	g := New(map[string]interface{}{"entities": []interface{}{"ipv4"}})
	r := g.Check(context.Background(), makeInput("Server at 192.168.1.100"))
	if r.Pass {
		t.Fatal("expected IPv4 detection")
	}
	assertEntityFound(t, r, "ipv4")
}

func TestDetect_IPv6(t *testing.T) {
	g := New(map[string]interface{}{"entities": []interface{}{"ipv6"}})
	r := g.Check(context.Background(), makeInput("IPv6: 2001:0db8:85a3:0000:0000:8a2e:0370:7334"))
	if r.Pass {
		t.Fatal("expected IPv6 detection")
	}
}

func TestDetect_AWSKey(t *testing.T) {
	g := New(map[string]interface{}{"entities": []interface{}{"aws_key"}})
	r := g.Check(context.Background(), makeInput("Key: AKIAIOSFODNN7EXAMPLE"))
	if r.Pass {
		t.Fatal("expected AWS key detection")
	}
	assertEntityFound(t, r, "aws_key")
}

func TestDetect_APIKey(t *testing.T) {
	g := New(map[string]interface{}{"entities": []interface{}{"api_key"}})
	r := g.Check(context.Background(), makeInput("Use sk-abcdefghijklmnopqrstuvwxyz for auth"))
	if r.Pass {
		t.Fatal("expected API key detection")
	}
}

func TestDetect_URLCredentials(t *testing.T) {
	g := New(map[string]interface{}{"entities": []interface{}{"url_credentials"}})
	r := g.Check(context.Background(), makeInput("Connect to https://admin:password123@db.example.com"))
	if r.Pass {
		t.Fatal("expected URL credentials detection")
	}
}

func TestDetect_MACAddress(t *testing.T) {
	g := New(map[string]interface{}{"entities": []interface{}{"mac_address"}})
	r := g.Check(context.Background(), makeInput("Device MAC: 00:1A:2B:3C:4D:5E"))
	if r.Pass {
		t.Fatal("expected MAC address detection")
	}
}

func TestDetect_IBAN(t *testing.T) {
	g := New(map[string]interface{}{"entities": []interface{}{"iban"}})
	r := g.Check(context.Background(), makeInput("Transfer to GB29NWBK60161331926819"))
	if r.Pass {
		t.Fatal("expected IBAN detection")
	}
}

func TestDetect_MRN(t *testing.T) {
	g := New(map[string]interface{}{"entities": []interface{}{"mrn"}})
	r := g.Check(context.Background(), makeInput("Patient MRN-12345678"))
	if r.Pass {
		t.Fatal("expected MRN detection")
	}
}

// --- Remediation Tests ---

func TestRemediation_Mask(t *testing.T) {
	g := New(map[string]interface{}{
		"remediation": "mask",
		"entities":    []interface{}{"email"},
	})
	input := makeInput("Email: alice@example.com")
	r := g.Check(context.Background(), input)
	if r.Pass {
		t.Fatal("expected PII detection")
	}

	// Check message was mutated.
	var content string
	json.Unmarshal(input.Request.Messages[0].Content, &content)
	if !strings.Contains(content, "***") {
		t.Errorf("expected masked content, got %q", content)
	}
	if strings.Contains(content, "alice@example.com") {
		t.Errorf("original email should be replaced")
	}
}

func TestRemediation_Redact(t *testing.T) {
	g := New(map[string]interface{}{
		"remediation": "redact",
		"entities":    []interface{}{"ssn"},
	})
	input := makeInput("SSN: 123-45-6789")
	g.Check(context.Background(), input)

	var content string
	json.Unmarshal(input.Request.Messages[0].Content, &content)
	if !strings.Contains(content, "[REDACTED:ssn]") {
		t.Errorf("expected redacted content, got %q", content)
	}
}

func TestRemediation_Hash(t *testing.T) {
	g := New(map[string]interface{}{
		"remediation": "hash",
		"entities":    []interface{}{"email"},
	})
	input := makeInput("Email: alice@example.com")
	g.Check(context.Background(), input)

	var content string
	json.Unmarshal(input.Request.Messages[0].Content, &content)
	if !strings.Contains(content, "[SHA:") {
		t.Errorf("expected hashed content, got %q", content)
	}
}

func TestRemediation_Block_NoMutation(t *testing.T) {
	g := New(map[string]interface{}{
		"remediation": "block",
		"entities":    []interface{}{"email"},
	})
	input := makeInput("Email: alice@example.com")
	r := g.Check(context.Background(), input)
	if r.Pass {
		t.Fatal("expected PII detection")
	}

	// Message should NOT be mutated in block mode.
	var content string
	json.Unmarshal(input.Request.Messages[0].Content, &content)
	if !strings.Contains(content, "alice@example.com") {
		t.Error("block mode should not mutate content")
	}
}

// --- Score Calculation Tests ---

func TestScore_SingleDetection(t *testing.T) {
	g := New(map[string]interface{}{
		"entities":     []interface{}{"email"},
		"max_entities": 1,
	})
	r := g.Check(context.Background(), makeInput("alice@example.com"))
	if r.Score != 1.0 {
		t.Errorf("expected score 1.0, got %f", r.Score)
	}
}

func TestScore_MultipleDetections(t *testing.T) {
	g := New(map[string]interface{}{
		"entities":     []interface{}{"email"},
		"max_entities": 5,
	})
	r := g.Check(context.Background(), makeInput("Emails: a@b.com and c@d.com"))
	expected := 2.0 / 5.0
	if r.Score != expected {
		t.Errorf("expected score %f, got %f", expected, r.Score)
	}
}

func TestScore_CappedAtOne(t *testing.T) {
	g := New(map[string]interface{}{
		"entities":     []interface{}{"email"},
		"max_entities": 1,
	})
	r := g.Check(context.Background(), makeInput("Emails: a@b.com and c@d.com and e@f.com"))
	if r.Score != 1.0 {
		t.Errorf("expected score capped at 1.0, got %f", r.Score)
	}
}

// --- Entity Filtering Tests ---

func TestEntityFiltering_OnlySpecified(t *testing.T) {
	g := New(map[string]interface{}{
		"entities": []interface{}{"email"},
	})
	// SSN should NOT be detected when only email is enabled.
	r := g.Check(context.Background(), makeInput("My SSN is 123-45-6789"))
	if !r.Pass {
		t.Fatal("SSN should not be detected when only email is enabled")
	}
}

func TestEntityFiltering_AllWhenEmpty(t *testing.T) {
	g := New(nil) // nil config = all entities enabled
	r := g.Check(context.Background(), makeInput("Email: alice@example.com"))
	if r.Pass {
		t.Fatal("expected detection with all entities enabled")
	}
}

// --- Content Format Tests ---

func TestMultimodalContent_ArrayForm(t *testing.T) {
	parts := []map[string]interface{}{
		{"type": "text", "text": "My email is alice@example.com"},
		{"type": "image_url", "image_url": map[string]string{"url": "https://img.example.com/pic.png"}},
	}
	raw, _ := json.Marshal(parts)
	g := New(map[string]interface{}{"entities": []interface{}{"email"}})
	input := &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{
			Model: "gpt-4o",
			Messages: []models.Message{
				{Role: "user", Content: raw},
			},
		},
		Metadata: map[string]string{},
	}
	r := g.Check(context.Background(), input)
	if r.Pass {
		t.Fatal("expected email detection in array content")
	}
}

func TestMultimodalContent_ImageOnly(t *testing.T) {
	parts := []map[string]interface{}{
		{"type": "image_url", "image_url": map[string]string{"url": "https://img.example.com/pic.png"}},
	}
	raw, _ := json.Marshal(parts)
	g := New(map[string]interface{}{"entities": []interface{}{"email"}})
	input := &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{
			Model:    "gpt-4o",
			Messages: []models.Message{{Role: "user", Content: raw}},
		},
		Metadata: map[string]string{},
	}
	r := g.Check(context.Background(), input)
	if !r.Pass {
		t.Fatal("no text content should mean pass")
	}
}

// --- Edge Cases ---

func TestNilInput(t *testing.T) {
	g := New(nil)
	r := g.Check(context.Background(), nil)
	if !r.Pass {
		t.Fatal("nil input should pass")
	}
}

func TestNilRequest(t *testing.T) {
	g := New(nil)
	r := g.Check(context.Background(), &guardrails.CheckInput{})
	if !r.Pass {
		t.Fatal("nil request should pass")
	}
}

func TestEmptyMessages(t *testing.T) {
	g := New(nil)
	r := g.Check(context.Background(), &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{Model: "gpt-4o"},
	})
	if !r.Pass {
		t.Fatal("empty messages should pass")
	}
}

func TestEmptyContent(t *testing.T) {
	g := New(map[string]interface{}{"entities": []interface{}{"email"}})
	input := &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{
			Model:    "gpt-4o",
			Messages: []models.Message{{Role: "user"}},
		},
		Metadata: map[string]string{},
	}
	r := g.Check(context.Background(), input)
	if !r.Pass {
		t.Fatal("empty content should pass")
	}
}

func TestCleanText_NoPII(t *testing.T) {
	g := New(nil)
	r := g.Check(context.Background(), makeInput("Hello, how are you today?"))
	if !r.Pass {
		t.Fatal("clean text should pass")
	}
	if r.Score != 0 {
		t.Errorf("expected score 0, got %f", r.Score)
	}
}

// --- Post-Stage (Response) Tests ---

func TestPostStage_ResponseDetection(t *testing.T) {
	g := New(map[string]interface{}{"entities": []interface{}{"email"}})
	input := makeResponseInput("Contact support at help@company.com")
	r := g.Check(context.Background(), input)
	if r.Pass {
		t.Fatal("expected email detection in response")
	}
	assertEntityFound(t, r, "email")
}

func TestPostStage_ResponseRemediation(t *testing.T) {
	g := New(map[string]interface{}{
		"remediation": "redact",
		"entities":    []interface{}{"email"},
	})
	input := makeResponseInput("Email: admin@corp.com")
	g.Check(context.Background(), input)

	var content string
	json.Unmarshal(input.Response.Choices[0].Message.Content, &content)
	if !strings.Contains(content, "[REDACTED:email]") {
		t.Errorf("expected redacted response content, got %q", content)
	}
}

// --- Multiple Entities Tests ---

func TestMultipleEntities_SameMessage(t *testing.T) {
	g := New(map[string]interface{}{
		"entities": []interface{}{"email", "ssn"},
	})
	r := g.Check(context.Background(), makeInput("Email: a@b.com, SSN: 123-45-6789"))
	if r.Pass {
		t.Fatal("expected multiple detections")
	}
	details := r.Details["entities_found"].(int)
	if details < 2 {
		t.Errorf("expected at least 2 entities, got %d", details)
	}
}

func TestMultipleMessages(t *testing.T) {
	raw1, _ := json.Marshal("First message with a@b.com")
	raw2, _ := json.Marshal("Second message with 123-45-6789")
	g := New(map[string]interface{}{
		"entities": []interface{}{"email", "ssn"},
	})
	input := &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{
			Model: "gpt-4o",
			Messages: []models.Message{
				{Role: "user", Content: raw1},
				{Role: "assistant", Content: raw2},
			},
		},
		Metadata: map[string]string{},
	}
	r := g.Check(context.Background(), input)
	if r.Pass {
		t.Fatal("expected detections across messages")
	}
	details := r.Details["entities_found"].(int)
	if details < 2 {
		t.Errorf("expected 2+ entities across messages, got %d", details)
	}
}

// --- Name & Stage Tests ---

func TestName(t *testing.T) {
	g := New(nil)
	if g.Name() != "pii-detection" {
		t.Errorf("expected name pii-detection, got %s", g.Name())
	}
}

func TestStage(t *testing.T) {
	g := New(nil)
	if g.Stage() != guardrails.StagePre {
		t.Error("expected StagePre")
	}
}

// --- Config Parsing Tests ---

func TestConfig_DefaultRemediation(t *testing.T) {
	g := New(nil)
	if g.remediation != RemediationBlock {
		t.Errorf("expected default remediation block, got %d", g.remediation)
	}
}

func TestConfig_DefaultMaxEntities(t *testing.T) {
	g := New(nil)
	if g.maxEntities != 1 {
		t.Errorf("expected default max_entities 1, got %d", g.maxEntities)
	}
}

func TestConfig_InvalidMaxEntities(t *testing.T) {
	g := New(map[string]interface{}{"max_entities": 0})
	if g.maxEntities != 1 {
		t.Errorf("expected max_entities corrected to 1, got %d", g.maxEntities)
	}
}

func TestConfig_FloatMaxEntities(t *testing.T) {
	g := New(map[string]interface{}{"max_entities": float64(3)})
	if g.maxEntities != 3 {
		t.Errorf("expected max_entities 3 from float64, got %d", g.maxEntities)
	}
}

// --- Remediation Application Order ---

func TestRemediation_MultipleInSameMessage(t *testing.T) {
	g := New(map[string]interface{}{
		"remediation": "redact",
		"entities":    []interface{}{"email"},
	})
	input := makeInput("first@a.com and second@b.com are contacts")
	g.Check(context.Background(), input)

	var content string
	json.Unmarshal(input.Request.Messages[0].Content, &content)
	count := strings.Count(content, "[REDACTED:email]")
	if count != 2 {
		t.Errorf("expected 2 redacted emails, got %d in %q", count, content)
	}
	if strings.Contains(content, "@") {
		t.Error("original emails should be fully replaced")
	}
}

func TestRemediation_OverlappingDetections(t *testing.T) {
	g := New(map[string]interface{}{"remediation": "redact"})
	input := makeInput("connect to https://admin:hunter2@db.example.com now")
	g.Check(context.Background(), input) // used to panic: slice bounds out of range

	var content string
	json.Unmarshal(input.Request.Messages[0].Content, &content)
	if strings.Contains(content, "hunter2") || strings.Contains(content, "admin") {
		t.Errorf("credentials leaked after redaction: %q", content)
	}
}

func TestRemediation_PartialOverlap(t *testing.T) {
	text := "0123456789abcdefghij"
	detections := []Detection{
		{EntityType: "a", Value: text[0:10], Start: 0, End: 10},
		{EntityType: "b", Value: text[5:15], Start: 5, End: 15},
	}

	got := string(remediateContent(json.RawMessage(`"`+text+`"`), text, detections, RemediationRedact))
	if got != `"[REDACTED:a]fghij"` {
		t.Errorf("got %q, want both values redacted as one span", got)
	}
}

// --- Integration with Engine ---

func TestIntegration_EngineBlock(t *testing.T) {
	g := New(map[string]interface{}{
		"entities": []interface{}{"ssn"},
	})

	input := &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{
			Model: "gpt-4o",
			Messages: []models.Message{
				{Role: "user", Content: json.RawMessage(`"My SSN is 123-45-6789"`)},
			},
		},
		Metadata: map[string]string{},
	}

	result := g.Check(context.Background(), input)
	if result.Pass {
		t.Fatal("expected block on SSN")
	}
	if result.Score == 0 {
		t.Error("expected non-zero score")
	}
	if !strings.Contains(result.Message, "ssn") {
		t.Errorf("expected message mentioning ssn, got %q", result.Message)
	}
}

// --- Details Tests ---

func TestDetails_Structure(t *testing.T) {
	g := New(map[string]interface{}{
		"entities": []interface{}{"email"},
	})
	r := g.Check(context.Background(), makeInput("Email: test@example.com"))
	if r.Pass {
		t.Fatal("expected detection")
	}

	count, ok := r.Details["entities_found"].(int)
	if !ok || count != 1 {
		t.Errorf("expected entities_found=1, got %v", r.Details["entities_found"])
	}

	detections, ok := r.Details["detections"].([]interface{})
	if !ok || len(detections) != 1 {
		t.Fatalf("expected 1 detection, got %v", r.Details["detections"])
	}

	det := detections[0].(map[string]interface{})
	if det["type"] != "email" {
		t.Errorf("expected type email, got %v", det["type"])
	}
}

// --- Multi-Part Remediation Tests ---

func TestMultimodalRemediation_DefaultDropsNonTextAndKeepsStructuredText(t *testing.T) {
	parts := []map[string]interface{}{
		{"type": "text", "text": "Reach me at alice@example.com"},
		{"type": "image_url", "image_url": map[string]string{"url": "https://img.example.com/id.png"}},
		{"type": "text", "text": "Thanks"},
	}
	raw, _ := json.Marshal(parts)
	g := New(map[string]interface{}{
		"entities":    []interface{}{"email"},
		"remediation": "redact",
	})
	input := &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{
			Model:    "gpt-4o",
			Messages: []models.Message{{Role: "user", Content: raw}},
		},
		Metadata: map[string]string{},
	}

	r := g.Check(context.Background(), input)
	if r.Pass {
		t.Fatal("expected PII detection on multi-part message")
	}

	var got []map[string]interface{}
	if err := json.Unmarshal(input.Request.Messages[0].Content, &got); err != nil {
		t.Fatalf("expected structured array content after remediation, got %s: %v", string(input.Request.Messages[0].Content), err)
	}
	if len(got) != 2 {
		t.Fatalf("expected 2 text parts (non-text dropped by default), got %d: %+v", len(got), got)
	}
	if got[0]["type"] != "text" || got[0]["text"] != "Reach me at [REDACTED:email]" {
		t.Errorf("unexpected first part: %+v", got[0])
	}
	if got[1]["type"] != "text" || got[1]["text"] != "Thanks" {
		t.Errorf("unexpected second part: %+v", got[1])
	}
}

func TestMultimodalRemediation_KeepNonTextPartsOptIn(t *testing.T) {
	parts := []map[string]interface{}{
		{"type": "text", "text": "Reach me at alice@example.com", "cache_control": map[string]string{"type": "ephemeral"}},
		{"type": "image_url", "image_url": map[string]string{"url": "https://img.example.com/id.png"}},
	}
	raw, _ := json.Marshal(parts)
	g := New(map[string]interface{}{
		"entities":            []interface{}{"email"},
		"remediation":         "mask",
		"keep_non_text_parts": true,
	})
	input := &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{
			Model:    "gpt-4o",
			Messages: []models.Message{{Role: "user", Content: raw}},
		},
		Metadata: map[string]string{},
	}

	r := g.Check(context.Background(), input)
	if r.Pass {
		t.Fatal("expected PII detection")
	}

	var got []map[string]interface{}
	if err := json.Unmarshal(input.Request.Messages[0].Content, &got); err != nil {
		t.Fatalf("expected structured array content, got %s: %v", string(input.Request.Messages[0].Content), err)
	}
	if len(got) != 2 {
		t.Fatalf("expected 2 parts with keep_non_text_parts=true, got %d: %+v", len(got), got)
	}
	if got[0]["text"] != "Reach me at ***" {
		t.Errorf("unexpected remediated text: %+v", got[0])
	}
	if got[0]["cache_control"] == nil {
		t.Errorf("expected extra fields on text part to be preserved: %+v", got[0])
	}
	if got[1]["type"] != "image_url" {
		t.Errorf("expected image_url part preserved in place, got %+v", got[1])
	}
}

func TestMultimodalRemediation_MatchSpanningAdjacentTextParts(t *testing.T) {
	parts := []map[string]interface{}{
		{"type": "text", "text": "Card 4111 1111"},
		{"type": "text", "text": "1111 1111 confirmed"},
	}
	raw, _ := json.Marshal(parts)
	g := New(map[string]interface{}{
		"entities":    []interface{}{"credit_card"},
		"remediation": "redact",
	})
	input := &guardrails.CheckInput{
		Request: &models.ChatCompletionRequest{
			Model:    "gpt-4o",
			Messages: []models.Message{{Role: "user", Content: raw}},
		},
		Metadata: map[string]string{},
	}

	r := g.Check(context.Background(), input)
	if r.Pass {
		t.Fatal("expected spanning credit_card detection")
	}

	var got []map[string]interface{}
	if err := json.Unmarshal(input.Request.Messages[0].Content, &got); err != nil {
		t.Fatalf("expected structured array content, got %s: %v", string(input.Request.Messages[0].Content), err)
	}
	if len(got) != 2 {
		t.Fatalf("expected 2 text parts, got %d: %+v", len(got), got)
	}
	if got[0]["text"] != "Card [REDACTED:credit_card]" {
		t.Errorf("unexpected first part: %q", got[0]["text"])
	}
	if got[1]["text"] != " confirmed" {
		t.Errorf("unexpected second part: %q", got[1]["text"])
	}
	if strings.Contains(string(input.Request.Messages[0].Content), "4111") || strings.Contains(string(input.Request.Messages[0].Content), "1111") {
		t.Fatalf("raw credit card digits survived remediation: %s", string(input.Request.Messages[0].Content))
	}
}

// The rewrite of a message keeps the form of each part.
func TestRemediationKeepsTheFormOfAPart(t *testing.T) {
	const image = `{"type":"image_url","image_url":{"url":"https://img.example.com/a.png"}}`
	for _, tc := range []struct {
		in, want string
		keep     bool
	}{
		{in: `["to alice@example.com","b"]`, want: `["to ***","b"]`},
		{in: `{"n":1,"type":"text","text":"to alice@example.com"}`, want: `{"n":1,"type":"text","text":"to ***"}`},
		{in: `[{"type":"refusal","refusal":"to alice@example.com"},` + image + `]`, want: `[{"type":"refusal","refusal":"to ***"}]`},
		{in: `[{"type":"refusal","refusal":"to alice@example.com"},` + image + `]`, keep: true, want: `[{"type":"refusal","refusal":"to ***"},` + image + `]`},
		{in: `[{"type":"input_text","text":"to alice@example.com"},{"type":"new","content":["bob@example.com"]}]`, keep: true, want: `[{"type":"input_text","text":"to ***"},{"type":"new","content":["***"]}]`},
		{in: `[{"type":"input_text","text":"to alice@example.com"},{"type":"pdf","title":"scan","data":"QUFB"}]`, want: `[{"type":"input_text","text":"to ***"}]`},
		{in: `[{"type":"text","text":{"annotations":[{"type":"mail","url":"mailto:alice@example.com"}],"value":"to alice@example.com"}}]`,
			want: `[{"type":"text","text":{"annotations":[{"type":"mail","url":"mailto:alice@example.com"}],"value":"to ***"}}]`},
		{in: `["card 4111 1111",{"type":"refusal","refusal":"1111 1111 is mine"}]`, want: `["card ***",{"type":"refusal","refusal":" is mine"}]`},
		{in: `["to alice@example.com",{"type":"new","text":"b","content":[` + image + `]}]`, want: `["to ***"]`},
	} {
		g := New(map[string]interface{}{"entities": []interface{}{"email", "credit_card"}, "remediation": "mask", "keep_non_text_parts": tc.keep})
		input := &guardrails.CheckInput{Request: &models.ChatCompletionRequest{Messages: []models.Message{{Role: "user", Content: json.RawMessage(tc.in)}}}}
		r := g.Check(context.Background(), input)
		if got := string(input.Request.Messages[0].Content); r.Pass || got != tc.want {
			t.Errorf("%s: pass %v, got %s, want %s", tc.in, r.Pass, got, tc.want)
		}
	}
}

func TestValidateConfig_KeepNonTextPartsMustBeBool(t *testing.T) {
	g := New(map[string]interface{}{"keep_non_text_parts": "yes"})
	if err := g.ValidateConfig(); err == nil {
		t.Fatal("expected validation error for non-boolean keep_non_text_parts")
	}
	g2 := New(map[string]interface{}{"keep_non_text_parts": true})
	if err := g2.ValidateConfig(); err != nil {
		t.Fatalf("unexpected validation error for boolean keep_non_text_parts: %v", err)
	}
}

// helpers

func assertEntityFound(t *testing.T, r *guardrails.CheckResult, entityType string) {
	t.Helper()
	if r.Details == nil {
		t.Fatal("expected details in result")
	}
	detections, ok := r.Details["detections"].([]interface{})
	if !ok {
		t.Fatal("expected detections in details")
	}
	for _, d := range detections {
		det := d.(map[string]interface{})
		if det["type"] == entityType {
			return
		}
	}
	t.Errorf("entity type %q not found in detections", entityType)
}

func TestPIIRemediationModesMutateForwardedSSN(t *testing.T) {
	const syntheticSSN = "078-05-1120"
	cases := []struct {
		remediation string
		wantSubstr  string
	}{
		{remediation: "mask", wantSubstr: "***"},
		{remediation: "redact", wantSubstr: "[REDACTED:ssn]"},
		{remediation: "hash", wantSubstr: "[SHA:"},
	}
	for _, tc := range cases {
		t.Run(tc.remediation, func(t *testing.T) {
			g := New(map[string]interface{}{
				"entities":    []interface{}{"ssn"},
				"remediation": tc.remediation,
			})
			if !g.MutatesInput() {
				t.Fatalf("MutatesInput() = false for remediation=%q, want true", tc.remediation)
			}
			in := makeInput("My SSN is " + syntheticSSN + " please verify")
			res := g.Check(context.Background(), in)
			if res.Pass {
				t.Fatalf("Check() passed for SSN input with remediation=%q", tc.remediation)
			}
			var got string
			if err := json.Unmarshal(in.Request.Messages[0].Content, &got); err != nil {
				t.Fatalf("unmarshal mutated message: %v", err)
			}
			if strings.Contains(got, syntheticSSN) {
				t.Fatalf("mutated message still contains raw SSN: %q", got)
			}
			if !strings.Contains(got, tc.wantSubstr) {
				t.Fatalf("mutated message = %q, want substring %q", got, tc.wantSubstr)
			}
		})
	}
}

// pii-detection says it rewrites the request (guardrails.RequestRewriter)
// exactly when its remediation rewrites what it reads.
func TestRewritesRequest(t *testing.T) {
	var _ guardrails.RequestRewriter = New(nil)
	for _, tc := range []struct {
		remediation string
		want        bool
	}{{"", false}, {"block", false}, {"mask", true}, {"redact", true}, {"hash", true}} {
		g := New(map[string]interface{}{"remediation": tc.remediation})
		if got := g.RewritesRequest(); got != tc.want {
			t.Errorf("remediation %q: RewritesRequest = %v, want %v", tc.remediation, got, tc.want)
		}
	}
}

// pii-detection can rewrite the request it reads whatever one check of it
// does (guardrails.Masker), so an organization's check of it may take the
// action "mask". Masked is a check that rewrites: a copy that masks for a
// check that only reports (remediation block, the default), the check
// itself for one whose remediation already rewrites. The copy leaves the
// check it came from as it was.
func TestMasked(t *testing.T) {
	var _ guardrails.Masker = New(nil)
	for _, tc := range []struct {
		remediation, want string
		self              bool
	}{
		{"", "My SSN is ***.", false},
		{"block", "My SSN is ***.", false},
		{"mask", "My SSN is ***.", true},
		{"redact", "My SSN is [REDACTED:ssn].", true},
	} {
		t.Run(tc.remediation, func(t *testing.T) {
			g := New(map[string]interface{}{"remediation": tc.remediation})
			masked := g.Masked()
			if (masked == guardrails.Guardrail(g)) != tc.self {
				t.Errorf("Masked returned the check itself: %v, want %v", masked == guardrails.Guardrail(g), tc.self)
			}
			input := makeInput("My SSN is 123-45-6789.")
			result := masked.Check(context.Background(), input)
			if result.Pass {
				t.Fatal("the masked check did not match the number")
			}
			var got string
			_ = json.Unmarshal(input.Request.Messages[0].Content, &got)
			if got != tc.want {
				t.Errorf("the masked check left %q, want %q", got, tc.want)
			}

			plain := makeInput("My SSN is 123-45-6789.")
			g.Check(context.Background(), plain)
			var kept string
			_ = json.Unmarshal(plain.Request.Messages[0].Content, &kept)
			if !tc.self && kept != "My SSN is 123-45-6789." {
				t.Errorf("the check Masked was taken from now rewrites: %q", kept)
			}
		})
	}
}

// Regression tests for OME-1532: UUIDs, git SHAs, hex tokens, hyphenated IDs,
// and ordinary ISO/calendar dates must not be falsely flagged as phone or dob.
func TestOME1532_PhoneAndDOBFalsePositives(t *testing.T) {
	g := New(nil) // all default detectors enabled
	benign := []struct {
		name string
		text string
	}{
		{"uuid_with_digit_tail", "Track request 550e8400-e29b-41d4-a716-446655440000 in logs"},
		{"uuid_all_digit_segment", "id=12345678-2345-41d4-8901-234567890123"},
		{"git_sha_40_hex_digit_run", "Deployed commit a1b2c3d45551234567890abcdef1234567890abc to prod"},
		{"git_sha_leading_digits", "Commit 5551234567deadbeef0123456789abcdef012345 merged"},
		{"git_sha_all_digits", "Commit 2345678901234567890123456789012345678901 verified"},
		{"hex_token_16", "trace_id=dead555123456789"},
		{"unix_timestamp", "ts=1733840000"},
		{"hyphenated_id", "resource abc-555-123-4567-xyz created"},
		{"dotted_version", "version 1.555.123.4567.2 released"},
		{"underscored_token", "order_555-123-4567_processed"},
		{"ordinary_iso_date", "The meeting is at 10:30 on 2026-12-10"},
		{"ordinary_slash_date", "Invoice generated on 05/14/2026 for Q2"},
	}
	for _, tc := range benign {
		t.Run("benign/"+tc.name, func(t *testing.T) {
			r := g.Check(context.Background(), makeInput(tc.text))
			if !r.Pass {
				t.Errorf("expected pass for %q, got blocked: %s (%+v)", tc.text, r.Message, r.Details)
			}
		})
	}

	// Real phones, cued DOBs, and SSNs must still be detected.
	flagged := []struct {
		name       string
		text       string
		entityType string
	}{
		{"phone_parens", "Call me at (555) 123-4567.", "phone"},
		{"phone_plus1_dash", "Phone: +1-555-123-4567", "phone"},
		{"phone_dots", "Reach me at 555.123.4567!", "phone"},
		{"phone_dashes", "Support line 555-123-4567", "phone"},
		{"phone_spaces", "Dial 555 123 4567 now", "phone"},
		{"phone_e164", "SMS +15551234567 for updates", "phone"},
		{"dob_iso", "DOB: 1990-05-14", "dob"},
		{"dob_phrase", "Date of birth: 05/14/1990", "dob"},
		{"dob_born", "Customer was born on 1985-11-23.", "dob"},
		{"ssn", "SSN 123-45-6789", "ssn"},
	}
	for _, tc := range flagged {
		t.Run("flagged/"+tc.name, func(t *testing.T) {
			r := g.Check(context.Background(), makeInput(tc.text))
			if r.Pass {
				t.Fatalf("expected %s detection for %q, got pass", tc.entityType, tc.text)
			}
			assertEntityFound(t, r, tc.entityType)
		})
	}
}

// TestOME1532_EntityOptOutOmittingPhoneAndDOBStillBlocksSSN verifies that
// configuring a non-empty entity selection that omits phone and dob while
// retaining ssn allows delimited phones and cued DOBs to pass while continuing
// to block synthetic SSNs (OME-1532 opt-out regression).
func TestOME1532_EntityOptOutOmittingPhoneAndDOBStillBlocksSSN(t *testing.T) {
	configs := []struct {
		name     string
		entities []interface{}
	}{
		{"ssn_only", []interface{}{"ssn"}},
		{"ssn_and_email_without_phone_or_dob", []interface{}{"ssn", "email"}},
	}
	for _, cfg := range configs {
		t.Run(cfg.name, func(t *testing.T) {
			g := New(map[string]interface{}{
				"entities": cfg.entities,
			})
			for _, allowed := range []struct {
				label string
				text  string
			}{
				{"delimited_phone_parens", "Call me at (555) 123-4567."},
				{"delimited_phone_plus1", "Phone: +1-555-123-4567"},
				{"cued_dob_iso", "DOB: 1990-05-14"},
				{"cued_dob_phrase", "Date of birth: 05/14/1990"},
			} {
				r := g.Check(context.Background(), makeInput(allowed.text))
				if !r.Pass {
					t.Errorf("%s (%q) should PASS when phone/dob omitted from entities=%v, got blocked: %s (%+v)",
						allowed.label, allowed.text, cfg.entities, r.Message, r.Details)
				}
			}

			r := g.Check(context.Background(), makeInput("Employee SSN 123-45-6789"))
			if r.Pass {
				t.Fatalf("synthetic SSN must STILL block when entities=%v", cfg.entities)
			}
			assertEntityFound(t, r, "ssn")
		})
	}
}

// Parts are decoded case-insensitively by the detector (and by providers), so
// remediation must rewrite keys like "Text"/"Type" too, never leaving raw PII.
func TestMultimodalRemediation_CaseInsensitivePartKeys(t *testing.T) {
	ssn := "123-45-6789"
	cases := []struct {
		name     string
		content  string
		keep     bool
		leaks    []string
		wantText string
	}{
		{
			name:     "capitalised Text key",
			content:  `[{"type":"text","Text":"alice@example.com"}]`,
			leaks:    []string{"alice"},
			wantText: "[REDACTED:email]",
		},
		{
			name:     "earlier Text key keeps offsets aligned",
			content:  `[{"type":"text","Text":"aaaa"},{"type":"text","text":"mail alice@example.com"}]`,
			leaks:    []string{"alice"},
			wantText: "aaaa mail [REDACTED:email]",
		},
		{
			name:     "duplicate text and Text keys",
			content:  `[{"type":"text","text":"hello","Text":"ssn ` + ssn + `"}]`,
			leaks:    []string{ssn},
			wantText: "hello ssn [REDACTED:ssn]",
		},
		{
			name:     "capitalised Type key with keep_non_text_parts",
			content:  `[{"Type":"text","text":"alice@example.com"},{"type":"image_url","image_url":{"url":"https://img.example.com/a.png"}}]`,
			keep:     true,
			leaks:    []string{"alice"},
			wantText: "[REDACTED:email]",
		},
		{
			name:     "Text key beside an empty text key",
			content:  `[{"type":"text","Text":"` + ssn + `","text":""},{"type":"text","text":"mail alice@example.com"}]`,
			leaks:    []string{"alice", ssn},
			wantText: "[REDACTED:ssn] mail [REDACTED:email]",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			g := New(map[string]interface{}{
				"entities":            []interface{}{"email", "ssn"},
				"remediation":         "redact",
				"keep_non_text_parts": tc.keep,
			})
			input := &guardrails.CheckInput{
				Request: &models.ChatCompletionRequest{
					Model:    "gpt-4o",
					Messages: []models.Message{{Role: "user", Content: json.RawMessage(tc.content)}},
				},
				Metadata: map[string]string{},
			}
			if r := g.Check(context.Background(), input); r.Pass {
				t.Fatal("expected PII detection")
			}
			out := input.Request.Messages[0].Content
			for _, leak := range tc.leaks {
				if strings.Contains(string(out), leak) {
					t.Errorf("remediated content still contains %q: %s", leak, out)
				}
			}
			text, ok := guardrails.ExtractContentText(out)
			if !ok || text != tc.wantText {
				t.Errorf("remediated text = %q (ok=%v), want %q; content %s", text, ok, tc.wantText, out)
			}
			if tc.keep && !strings.Contains(string(out), "image_url") {
				t.Errorf("expected non-text part kept: %s", out)
			}
		})
	}
}
