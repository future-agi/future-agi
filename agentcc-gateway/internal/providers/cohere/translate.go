package cohere

import (
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// --- Cohere v2 native types ---

type cohereRequest struct {
	Model          string            `json:"model"`
	Messages       []cohereMessage   `json:"messages"`
	Temperature    *float64          `json:"temperature,omitempty"`
	MaxTokens      *int              `json:"max_tokens,omitempty"`
	P              *float64          `json:"p,omitempty"`
	Seed           *int              `json:"seed,omitempty"`
	StopSequences  []string          `json:"stop_sequences,omitempty"`
	Stream         bool              `json:"stream,omitempty"`
	Tools          []cohereTool      `json:"tools,omitempty"`
	StrictTools    bool              `json:"strict_tools,omitempty"`
	ToolChoice     string            `json:"tool_choice,omitempty"`
	ResponseFormat *cohereRespFormat `json:"response_format,omitempty"`
}

type cohereMessage struct {
	Role       string           `json:"role"`
	Content    string           `json:"content,omitempty"`
	ToolCallID string           `json:"tool_call_id,omitempty"`
	ToolCalls  []cohereToolCall `json:"tool_calls,omitempty"`
	// ToolPlan is what the assistant said beside its calls. Cohere refuses such words
	// in the content.
	ToolPlan string `json:"tool_plan,omitempty"`
	// Parts takes the place of Content in a message with pictures, and in a tool
	// result without any output.
	Parts []cohereMessagePart `json:"-"`
}

type cohereMessagePart struct {
	Type     string          `json:"type"`
	Text     string          `json:"text,omitempty"`
	ImageURL *cohereImageURL `json:"image_url,omitempty"`
	Document *cohereDocument `json:"document,omitempty"`
}

type cohereDocument struct {
	Data map[string]string `json:"data"`
}

// emptyToolResult is the content of the result of a tool that gave nothing back.
// Cohere needs a content in each tool message, and its own LangChain integration
// writes an empty one like this: https://docs.cohere.com/reference/chat
func emptyToolResult() []cohereMessagePart {
	return []cohereMessagePart{{Type: "document", Document: &cohereDocument{Data: map[string]string{"output": ""}}}}
}

type cohereImageURL struct {
	URL    string `json:"url"`
	Detail string `json:"detail,omitempty"`
}

func (m cohereMessage) MarshalJSON() ([]byte, error) {
	type plain cohereMessage
	if len(m.Parts) == 0 {
		return json.Marshal(plain(m))
	}
	return json.Marshal(struct {
		plain
		Content []cohereMessagePart `json:"content"`
	}{plain(m), m.Parts})
}

// pictureParts is the content of a user message that has pictures in it, and nil
// for one without: https://docs.cohere.com/docs/image-inputs
func pictureParts(content json.RawMessage) []cohereMessagePart {
	var parts, kept []cohereMessagePart
	if json.Unmarshal(content, &parts) != nil {
		return nil
	}
	pictures := false
	for _, part := range parts {
		switch {
		case part.Type == "text" && part.Text != "":
			kept = append(kept, cohereMessagePart{Type: "text", Text: part.Text})
		case part.Type == "image_url" && part.ImageURL != nil:
			pictures = true
			kept = append(kept, part)
		}
	}
	if !pictures {
		return nil
	}
	return kept
}

type cohereTool struct {
	Type     string             `json:"type"`
	Function cohereToolFunction `json:"function"`
}

type cohereToolFunction struct {
	Name        string          `json:"name"`
	Description string          `json:"description,omitempty"`
	Parameters  json.RawMessage `json:"parameters,omitempty"`
}

type cohereRespFormat struct {
	Type       string          `json:"type"`
	JSONSchema json.RawMessage `json:"json_schema,omitempty"`
}

type cohereResponse struct {
	ID           string            `json:"id"`
	Message      cohereRespMessage `json:"message"`
	FinishReason string            `json:"finish_reason"`
	Usage        *cohereUsage      `json:"usage,omitempty"`
}

type cohereRespMessage struct {
	Role      string              `json:"role"`
	Content   []cohereContentPart `json:"content,omitempty"`
	ToolCalls []cohereToolCall    `json:"tool_calls,omitempty"`
}

type cohereContentPart struct {
	Type string `json:"type"`
	Text string `json:"text"`
}

type cohereToolCall struct {
	ID       string             `json:"id"`
	Type     string             `json:"type"`
	Function cohereToolCallFunc `json:"function"`
}

type cohereToolCallFunc struct {
	Name      string `json:"name"`
	Arguments string `json:"arguments"`
}

type cohereUsage struct {
	BilledUnits *cohereBilledUnits `json:"billed_units,omitempty"`
	Tokens      *cohereTokens      `json:"tokens,omitempty"`
	// CachedTokens is how many of the input tokens came from Cohere's cache. The
	// API says it as a double: https://docs.cohere.com/reference/chat
	CachedTokens float64 `json:"cached_tokens,omitempty"`
}

type cohereBilledUnits struct {
	InputTokens  *int `json:"input_tokens"`
	OutputTokens *int `json:"output_tokens"`
	// SearchUnits is what Cohere bills a rerank call by.
	SearchUnits int `json:"search_units,omitempty"`
}

type cohereTokens struct {
	InputTokens  *int `json:"input_tokens"`
	OutputTokens *int `json:"output_tokens"`
}

// --- Translation functions ---

func translateRequest(req *models.ChatCompletionRequest) *cohereRequest {
	cr := &cohereRequest{
		Model:       resolveModelName(req.Model),
		Temperature: req.Temperature,
		P:           req.TopP,
		Stream:      req.Stream,
	}

	if req.MaxTokens != nil {
		cr.MaxTokens = req.MaxTokens
	} else if req.MaxCompletionTokens != nil {
		cr.MaxTokens = req.MaxCompletionTokens
	}

	if models.CohereTakesSeed(req) {
		cr.Seed = req.Seed
	}

	// Parse stop sequences.
	if len(req.Stop) > 0 {
		var stops []string
		if err := json.Unmarshal(req.Stop, &stops); err != nil {
			var single string
			if err := json.Unmarshal(req.Stop, &single); err == nil {
				stops = []string{single}
			}
		}
		cr.StopSequences = stops
	}

	// Convert messages.
	for _, msg := range common.PicturesAfterToolResults(models.MessagesFor(models.RouteCohere, req), nil) {
		cm := cohereMessage{
			Role:    mapRoleToCohere(msg.Role),
			Content: extractTextContent(msg.Content),
		}
		if msg.Role == "user" {
			cm.Parts = pictureParts(msg.Content)
		}
		// Cohere v2 tool role messages require tool_call_id.
		if msg.Role == "tool" && msg.ToolCallID != "" {
			cm.ToolCallID = msg.ToolCallID
		}
		if msg.Role == "tool" && cm.Content == "" {
			cm.Parts = emptyToolResult()
		}
		// Handle assistant messages with tool calls: serialize tool_calls into
		// the Cohere message so the conversation context is preserved.
		if msg.Role == "assistant" && len(msg.ToolCalls) > 0 {
			cr.Messages = append(cr.Messages, translateAssistantToolCallMessage(msg))
			continue
		}
		cr.Messages = append(cr.Messages, cm)
	}

	// Translate tools.
	if len(req.Tools) > 0 {
		strictCount := 0
		for _, t := range req.Tools {
			// A named declaration without "type" is a function too
			// (models.Tool.IsFunction), as tool_choice validation counts it.
			if !t.IsFunction() {
				continue
			}
			if t.Function.Strict != nil && *t.Function.Strict {
				strictCount++
			}
			cr.Tools = append(cr.Tools, cohereTool{
				Type: "function",
				Function: cohereToolFunction{
					Name:        t.Function.Name,
					Description: t.Function.Description,
					Parameters:  t.Function.Parameters,
				},
			})
		}
		cr.StrictTools = strictCount > 0 && strictCount == len(cr.Tools)
	}

	// Cohere v2 tool_choice is "REQUIRED" or "NONE"; omitting it means auto.
	if len(cr.Tools) > 0 && len(req.ToolChoice) > 0 {
		var choice string
		if json.Unmarshal(req.ToolChoice, &choice) == nil {
			switch choice {
			case "required":
				cr.ToolChoice = "REQUIRED"
			case "none":
				cr.ToolChoice = "NONE"
			}
		}
	}

	// Response format. Cohere takes a schema as part of "json_object". One that
	// it would refuse is left out, which ChatRouteDrops names, and the model is
	// held to JSON only.
	if req.ResponseFormat != nil {
		cr.ResponseFormat = &cohereRespFormat{Type: req.ResponseFormat.Type}
		if req.ResponseFormat.Type == "json_schema" {
			cr.ResponseFormat = &cohereRespFormat{Type: "json_object", JSONSchema: models.CohereAnswerSchema(req)}
		}
	}

	return cr
}

func translateResponse(resp *cohereResponse, model string) *models.ChatCompletionResponse {
	msg := models.Message{
		Role: "assistant",
	}

	// Extract text content.
	var textParts []string
	for _, part := range resp.Message.Content {
		if part.Type == "text" {
			textParts = append(textParts, part.Text)
		}
	}
	if len(textParts) > 0 {
		combined := textParts[0]
		for i := 1; i < len(textParts); i++ {
			combined += textParts[i]
		}
		msg.Content = json.RawMessage(mustMarshal(combined))
	}

	// Map tool calls.
	var inputs common.CallInputs
	for i, tc := range resp.Message.ToolCalls {
		inputs.Begins()
		inputs.Reads(i, tc.Function.Arguments)
		msg.ToolCalls = append(msg.ToolCalls, models.ToolCall{
			ID:   tc.ID,
			Type: "function",
			Function: models.FunctionCall{
				Name:      tc.Function.Name,
				Arguments: tc.Function.Arguments,
			},
		})
	}
	for _, empty := range inputs.Empty(mapCohereFinishReason(resp.FinishReason)) {
		msg.ToolCalls[empty.Index].Function.Arguments = empty.Function.Arguments
	}

	result := &models.ChatCompletionResponse{
		ID:      resp.ID,
		Object:  "chat.completion",
		Created: time.Now().Unix(),
		Model:   model,
		Choices: []models.Choice{
			{
				Index:        0,
				Message:      msg,
				FinishReason: mapCohereFinishReason(resp.FinishReason),
			},
		},
	}

	if resp.Usage != nil {
		result.Usage = resp.Usage.toUsage()
	}

	return result
}

func translateAssistantToolCallMessage(msg models.Message) cohereMessage {
	cm := cohereMessage{Role: "assistant"}
	if plan := extractTextContent(msg.Content); strings.TrimSpace(plan) != "" {
		cm.ToolPlan = plan
	}
	for _, tc := range msg.ToolCalls {
		cm.ToolCalls = append(cm.ToolCalls, cohereToolCall{
			ID:   tc.ID,
			Type: "function",
			Function: cohereToolCallFunc{
				Name:      tc.Function.Name,
				Arguments: tc.Function.Arguments,
			},
		})
	}
	return cm
}

func mapRoleToCohere(role string) string {
	switch role {
	case "system", "developer":
		return "system"
	case "user":
		return "user"
	case "assistant":
		return "assistant"
	case "tool":
		return "tool"
	default:
		return role
	}
}

func mapCohereFinishReason(reason string) string {
	switch reason {
	case "COMPLETE":
		return "stop"
	case "MAX_TOKENS", "ERROR_LIMIT", "USER_CANCEL":
		// The context was full, or the answer was stopped: it is not whole.
		return "length"
	case "ERROR_TOXIC":
		return "content_filter"
	case "STOP_SEQUENCE":
		return "stop"
	case "TOOL_CALL":
		return "tool_calls"
	default:
		return "stop"
	}
}

// cohereFailure is the error of an answer that Cohere could not finish: the finish
// reasons ERROR and TIMEOUT. detail is Cohere's own text, when it gave one.
func cohereFailure(reason, detail string) error {
	switch reason {
	case "ERROR", "TIMEOUT":
	default:
		return nil
	}
	message := "cohere: the answer ended with " + reason
	if detail != "" {
		message += ": " + detail
	}
	return models.ErrStreamEnded(message)
}

func parseCohereError(status int, body []byte, secrets ...string) *models.APIError {
	var errResp struct {
		Message string `json:"message"`
	}
	if err := json.Unmarshal(body, &errResp); err == nil && errResp.Message != "" {
		return &models.APIError{
			Status:         mapCohereStatus(status),
			Type:           mapCohereErrorType(status),
			Code:           fmt.Sprintf("provider_%d", status),
			Message:        common.RedactProviderText(errResp.Message, secrets...),
			ProviderStatus: status,
		}
	}

	// Redact before the cut: a cut inside a URL or token can leave part of a
	// credential that no longer reads as one.
	msg := common.ErrorExcerpt(body, common.DefaultErrorExcerptLength, secrets...)
	e := models.ErrUpstreamProvider(status, fmt.Sprintf("cohere error (HTTP %d): %s", status, msg))
	e.ProviderStatus = status // A real HTTP refusal, not a synthetic gateway failure.
	return e
}

func mapCohereStatus(status int) int {
	switch {
	case status == 429:
		return http.StatusTooManyRequests
	case status >= 500:
		return http.StatusBadGateway
	case status >= 400:
		return status
	default:
		return http.StatusBadGateway
	}
}

func mapCohereErrorType(status int) string {
	switch {
	case status == 401:
		return models.ErrTypeAuthentication
	case status == 403:
		return models.ErrTypePermission
	case status == 404:
		return models.ErrTypeNotFound
	case status == 429:
		return models.ErrTypeRateLimit
	case status >= 400 && status < 500:
		return models.ErrTypeInvalidRequest
	default:
		return models.ErrTypeUpstream
	}
}

// --- Cohere v2 Embed types ---

type cohereEmbedRequest struct {
	Model          string   `json:"model"`
	Texts          []string `json:"texts"`
	InputType      string   `json:"input_type"`
	EmbeddingTypes []string `json:"embedding_types"`
}

type cohereEmbedResponse struct {
	ID         string           `json:"id"`
	Embeddings cohereEmbeddings `json:"embeddings"`
	Texts      []string         `json:"texts"`
	Meta       *cohereEmbedMeta `json:"meta,omitempty"`
}

type cohereEmbeddings struct {
	Float [][]float64 `json:"float"`
}

type cohereEmbedMeta struct {
	BilledUnits *cohereBilledUnits `json:"billed_units,omitempty"`
}

func translateEmbeddingRequest(req *models.EmbeddingRequest, headers map[string]string) *cohereEmbedRequest {
	model := resolveModelName(req.Model)

	// Parse input: can be a string or []string.
	var texts []string
	if len(req.Input) > 0 {
		var single string
		if err := json.Unmarshal(req.Input, &single); err == nil {
			texts = []string{single}
		} else {
			json.Unmarshal(req.Input, &texts)
		}
	}

	inputType := cohereInputType(req.InputType, headers)

	return &cohereEmbedRequest{
		Model:          model,
		Texts:          texts,
		InputType:      inputType,
		EmbeddingTypes: []string{"float"},
	}
}

// cohereInputTypes maps a request's input_type to Cohere's.
var cohereInputTypes = map[string]string{
	models.EmbeddingInputTypeQuery:          "search_query",
	models.EmbeddingInputTypeDocument:       "search_document",
	models.EmbeddingInputTypeClassification: "classification",
	models.EmbeddingInputTypeClustering:     "clustering",
}

// cohereInputType is the input_type an embed request goes out with: the
// request's own, mapped to Cohere's names; else the provider's static
// x-cohere-input-type header, which is only the default; else
// search_document.
func cohereInputType(requested string, headers map[string]string) string {
	if v, ok := cohereInputTypes[requested]; ok {
		return v
	}
	if v := headers["x-cohere-input-type"]; v != "" {
		return v
	}
	return "search_document"
}

func translateEmbeddingResponse(resp *cohereEmbedResponse, model string) *models.EmbeddingResponse {
	result := &models.EmbeddingResponse{
		Object: "list",
		Model:  model,
	}

	for i, emb := range resp.Embeddings.Float {
		embJSON, _ := json.Marshal(emb)
		result.Data = append(result.Data, models.EmbeddingData{
			Object:    "embedding",
			Index:     i,
			Embedding: embJSON,
		})
	}

	if resp.Meta != nil && resp.Meta.BilledUnits != nil && resp.Meta.BilledUnits.InputTokens != nil {
		result.Usage = &models.EmbeddingUsage{
			PromptTokens: *resp.Meta.BilledUnits.InputTokens,
			TotalTokens:  *resp.Meta.BilledUnits.InputTokens,
		}
	}

	return result
}

// --- Cohere v2 Rerank types ---

type cohereRerankRequest struct {
	Model           string   `json:"model"`
	Query           string   `json:"query"`
	Documents       []string `json:"documents"`
	TopN            *int     `json:"top_n,omitempty"`
	ReturnDocuments bool     `json:"return_documents,omitempty"`
}

type cohereRerankResponse struct {
	ID      string               `json:"id"`
	Results []cohereRerankResult `json:"results"`
	Meta    *cohereEmbedMeta     `json:"meta,omitempty"`
}

type cohereRerankResult struct {
	Index          int                   `json:"index"`
	RelevanceScore float64               `json:"relevance_score"`
	Document       *cohereRerankDocument `json:"document,omitempty"`
}

type cohereRerankDocument struct {
	Text string `json:"text"`
}

func translateRerankRequest(req *models.RerankRequest) *cohereRerankRequest {
	return &cohereRerankRequest{
		Model:           resolveModelName(req.Model),
		Query:           req.Query,
		Documents:       req.Documents,
		TopN:            req.TopN,
		ReturnDocuments: req.ReturnDocuments,
	}
}

func translateRerankResponse(resp *cohereRerankResponse) *models.RerankResponse {
	result := &models.RerankResponse{
		ID: resp.ID,
	}

	for _, r := range resp.Results {
		rr := models.RerankResult{
			Index:          r.Index,
			RelevanceScore: r.RelevanceScore,
		}
		if r.Document != nil {
			rr.Document = &models.RerankDocument{Text: r.Document.Text}
		}
		result.Results = append(result.Results, rr)
	}

	if resp.Meta != nil && resp.Meta.BilledUnits != nil {
		result.Meta = &models.RerankMeta{
			BilledUnits: map[string]int{
				"search_units": resp.Meta.BilledUnits.SearchUnits,
			},
		}
	}

	return result
}

// --- Helpers ---

func extractTextContent(content json.RawMessage) string {
	if len(content) == 0 {
		return ""
	}
	var s string
	if err := json.Unmarshal(content, &s); err == nil {
		return s
	}
	var parts []struct {
		Type string `json:"type"`
		Text string `json:"text"`
	}
	if err := json.Unmarshal(content, &parts); err == nil {
		var texts []string
		for _, p := range parts {
			if p.Type == "text" {
				texts = append(texts, p.Text)
			}
		}
		return strings.Join(texts, "")
	}
	return ""
}

func mustMarshal(v interface{}) string {
	b, _ := json.Marshal(v)
	return string(b)
}

func resolveModelName(model string) string {
	for i := 0; i < len(model); i++ {
		if model[i] == '/' {
			return model[i+1:]
		}
	}
	return model
}
