// Package gemini — local Gemini wire-format type definitions.
//
// These are minimal copies of the types in internal/providers/gemini/translate.go.
// We DO NOT import that package because it belongs to a different concern
// (outbound translation) and carries heavy dependencies. Copy only what's
// needed for inbound translation.
package gemini

import (
	"encoding/json"
	"fmt"
	"sync"

	"github.com/futureagi/agentcc-gateway/internal/genaifmt"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// ── Inbound request types ───────────────────────────────────────────────────

type geminiRequest struct {
	Contents               []geminiContent              `json:"contents"`
	SystemInstruction      *geminiContent               `json:"systemInstruction,omitempty"`
	ProtoSystemInstruction *geminiContent               `json:"system_instruction,omitempty"`
	GenerationConfig       *geminiGenerationConfig      `json:"generationConfig,omitempty"`
	ProtoGenerationConfig  *geminiGenerationConfig      `json:"generation_config,omitempty"`
	Tools                  []map[string]json.RawMessage `json:"tools,omitempty"`
	ToolConfig             *geminiToolConfig            `json:"toolConfig,omitempty"`
	ProtoToolConfig        *geminiToolConfig            `json:"tool_config,omitempty"`
	SafetySettings         []json.RawMessage            `json:"safetySettings,omitempty"`
	ProtoSafetySettings    []json.RawMessage            `json:"safety_settings,omitempty"`
	CachedContent          string                       `json:"cachedContent,omitempty"`
	ProtoCachedContent     string                       `json:"cached_content,omitempty"`
}

type geminiContent struct {
	Role  string       `json:"role,omitempty"`
	Parts []geminiPart `json:"parts,omitempty"`
}

// The Proto* fields are read from requests only; responses never set them.
type geminiPart struct {
	Text                     string                     `json:"text,omitempty"`
	Thought                  bool                       `json:"thought,omitempty"`
	InlineData               *geminiInlineData          `json:"inlineData,omitempty"`
	ProtoInlineData          *geminiInlineData          `json:"inline_data,omitempty"`
	FileData                 *geminiFileData            `json:"fileData,omitempty"`
	ProtoFileData            *geminiFileData            `json:"file_data,omitempty"`
	FunctionCall             *geminiFunctionCall        `json:"functionCall,omitempty"`
	ProtoFunctionCall        *geminiFunctionCall        `json:"function_call,omitempty"`
	FunctionResponse         *geminiFuncResponse        `json:"functionResponse,omitempty"`
	ProtoFunctionResponse    *geminiFuncResponse        `json:"function_response,omitempty"`
	ExecutableCode           *geminiExecutableCode      `json:"executableCode,omitempty"`
	ProtoExecutableCode      *geminiExecutableCode      `json:"executable_code,omitempty"`
	CodeExecutionResult      *geminiCodeExecutionResult `json:"codeExecutionResult,omitempty"`
	ProtoCodeExecutionResult *geminiCodeExecutionResult `json:"code_execution_result,omitempty"`
}

// MarshalJSON writes a part that holds nothing as an empty text. That is a part of
// its own for Google's SDKs, and {} is none.
func (p geminiPart) MarshalJSON() ([]byte, error) {
	if p == (geminiPart{}) {
		return []byte(`{"text":""}`), nil
	}
	type plain geminiPart
	return json.Marshal(plain(p))
}

type geminiInlineData struct {
	MimeType      string `json:"mimeType"`
	ProtoMimeType string `json:"mime_type,omitempty"`
	Data          string `json:"data"`
}

type geminiFileData struct {
	MimeType      string `json:"mimeType"`
	ProtoMimeType string `json:"mime_type,omitempty"`
	FileURI       string `json:"fileUri"`
	ProtoFileURI  string `json:"file_uri,omitempty"`
}

// givenID is the id that a client gives a call. It is a string. A number counts as its
// text, and any other value as no id: a client that sends one was answered before ids
// were read.
type givenID string

func (id *givenID) UnmarshalJSON(data []byte) error {
	var text string
	var number json.Number
	if json.Unmarshal(data, &text) != nil && json.Unmarshal(data, &number) == nil {
		text = number.String()
	}
	*id = givenID(text)
	return nil
}

type geminiFunctionCall struct {
	// ID is optional. A functionResponse with the same id answers this call.
	ID givenID `json:"id,omitempty"`
	// named says that such a response comes, before the next call with this id
	// (countTogether).
	named bool
	Name  string          `json:"name"`
	Args  json.RawMessage `json:"args"`
}

type geminiFuncResponse struct {
	// together is how many responses with this name and id come from this one on, before
	// the next such call (countTogether).
	together int
	ID       givenID         `json:"id,omitempty"`
	Name     string          `json:"name"`
	Response json.RawMessage `json:"response"`
	Parts    []geminiPart    `json:"parts,omitempty"`
}

// protoEnumValue accepts a ProtoJSON enum encoded as either a string name or
// an integer number (or null).
type protoEnumValue string

func (v *protoEnumValue) UnmarshalJSON(data []byte) error {
	if len(data) == 0 || string(data) == "null" {
		return nil
	}
	var s string
	if err := json.Unmarshal(data, &s); err == nil {
		*v = protoEnumValue(s)
		return nil
	}
	var n json.Number
	if err := json.Unmarshal(data, &n); err == nil {
		*v = protoEnumValue(n.String())
		return nil
	}
	return fmt.Errorf("gemini inbound: enum value must be a string or number")
}

type geminiExecutableCode struct {
	Language protoEnumValue `json:"language,omitempty"`
	Code     string         `json:"code,omitempty"`
}

type geminiCodeExecutionResult struct {
	Outcome protoEnumValue `json:"outcome,omitempty"`
	Output  string         `json:"output,omitempty"`
}

type geminiGenerationConfig struct {
	Temperature             *float64        `json:"temperature,omitempty"`
	TopP                    *float64        `json:"topP,omitempty"`
	ProtoTopP               *float64        `json:"top_p,omitempty"`
	TopK                    *float64        `json:"topK,omitempty"`
	ProtoTopK               *float64        `json:"top_k,omitempty"`
	MaxOutputTokens         *int            `json:"maxOutputTokens,omitempty"`
	ProtoMaxOutputTokens    *int            `json:"max_output_tokens,omitempty"`
	CandidateCount          *int            `json:"candidateCount,omitempty"`
	StopSequences           []string        `json:"stopSequences,omitempty"`
	ProtoStopSequences      []string        `json:"stop_sequences,omitempty"`
	ResponseMimeType        string          `json:"responseMimeType,omitempty"`
	ProtoResponseMimeType   string          `json:"response_mime_type,omitempty"`
	ResponseSchema          json.RawMessage `json:"responseSchema,omitempty"`
	ProtoResponseSchema     json.RawMessage `json:"response_schema,omitempty"`
	ResponseJSONSchema      json.RawMessage `json:"responseJsonSchema,omitempty"`
	ProtoResponseJSONSchema json.RawMessage `json:"response_json_schema,omitempty"`
	ResponseModalities      []string        `json:"responseModalities,omitempty"`
	ProtoResponseModalities []string        `json:"response_modalities,omitempty"`
}

type geminiFuncDecl struct {
	Name                      string          `json:"name"`
	Description               string          `json:"description,omitempty"`
	Parameters                json.RawMessage `json:"parameters,omitempty"`
	ParametersJSONSchema      json.RawMessage `json:"parametersJsonSchema,omitempty"`
	ProtoParametersJSONSchema json.RawMessage `json:"parameters_json_schema,omitempty"`
}

type geminiToolConfig struct {
	FunctionCallingConfig      *geminiFunctionCallingConfig `json:"functionCallingConfig,omitempty"`
	ProtoFunctionCallingConfig *geminiFunctionCallingConfig `json:"function_calling_config,omitempty"`
}

type geminiFunctionCallingConfig struct {
	Mode                      string   `json:"mode"`
	AllowedFunctionNames      []string `json:"allowedFunctionNames,omitempty"`
	ProtoAllowedFunctionNames []string `json:"allowed_function_names,omitempty"`
}

// ProtoJSON accepts either field-name spelling, but not both for one field.
func (r *geminiRequest) functionCallingConfig() (*geminiFunctionCallingConfig, error) {
	cfg := r.ToolConfig
	if r.ProtoToolConfig != nil {
		if cfg != nil {
			return nil, fmt.Errorf("gemini inbound: duplicate toolConfig")
		}
		cfg = r.ProtoToolConfig
	}
	if cfg == nil {
		return nil, nil
	}
	fc := cfg.FunctionCallingConfig
	if cfg.ProtoFunctionCallingConfig != nil {
		if fc != nil {
			return nil, fmt.Errorf("gemini inbound: duplicate functionCallingConfig")
		}
		fc = cfg.ProtoFunctionCallingConfig
	}
	if fc != nil && fc.ProtoAllowedFunctionNames != nil {
		if fc.AllowedFunctionNames != nil {
			return nil, fmt.Errorf("gemini inbound: duplicate allowedFunctionNames")
		}
		fc.AllowedFunctionNames = fc.ProtoAllowedFunctionNames
	}
	return fc, nil
}

// systemInstruction is read under either spelling, and refused under both.
func (r *geminiRequest) systemInstruction() (*geminiContent, error) {
	if r.ProtoSystemInstruction != nil {
		if r.SystemInstruction != nil {
			return nil, fmt.Errorf("gemini inbound: duplicate systemInstruction")
		}
		return r.ProtoSystemInstruction, nil
	}
	return r.SystemInstruction, nil
}

// generationConfig is read under either spelling, and refused under both.
func (r *geminiRequest) generationConfig() (*geminiGenerationConfig, error) {
	cfg := r.GenerationConfig
	if r.ProtoGenerationConfig != nil {
		if cfg != nil {
			return nil, fmt.Errorf("gemini inbound: duplicate generationConfig")
		}
		cfg = r.ProtoGenerationConfig
		r.GenerationConfig, r.ProtoGenerationConfig = cfg, nil
	}
	if cfg == nil {
		return nil, nil
	}
	if cfg.ProtoTopP != nil {
		if cfg.TopP != nil {
			return nil, fmt.Errorf("gemini inbound: duplicate topP")
		}
		cfg.TopP, cfg.ProtoTopP = cfg.ProtoTopP, nil
	}
	if cfg.ProtoTopK != nil {
		if cfg.TopK != nil {
			return nil, fmt.Errorf("gemini inbound: duplicate topK")
		}
		cfg.TopK, cfg.ProtoTopK = cfg.ProtoTopK, nil
	}
	if cfg.ProtoMaxOutputTokens != nil {
		if cfg.MaxOutputTokens != nil {
			return nil, fmt.Errorf("gemini inbound: duplicate maxOutputTokens")
		}
		cfg.MaxOutputTokens, cfg.ProtoMaxOutputTokens = cfg.ProtoMaxOutputTokens, nil
	}
	if cfg.ProtoStopSequences != nil {
		if cfg.StopSequences != nil {
			return nil, fmt.Errorf("gemini inbound: duplicate stopSequences")
		}
		cfg.StopSequences, cfg.ProtoStopSequences = cfg.ProtoStopSequences, nil
	}
	if cfg.ProtoResponseMimeType != "" {
		if cfg.ResponseMimeType != "" {
			return nil, fmt.Errorf("gemini inbound: duplicate responseMimeType")
		}
		cfg.ResponseMimeType, cfg.ProtoResponseMimeType = cfg.ProtoResponseMimeType, ""
	}
	if len(cfg.ProtoResponseSchema) > 0 {
		if len(cfg.ResponseSchema) > 0 {
			return nil, fmt.Errorf("gemini inbound: duplicate responseSchema")
		}
		cfg.ResponseSchema, cfg.ProtoResponseSchema = cfg.ProtoResponseSchema, nil
	}
	if len(cfg.ProtoResponseJSONSchema) > 0 {
		if len(cfg.ResponseJSONSchema) > 0 {
			return nil, fmt.Errorf("gemini inbound: duplicate responseJsonSchema")
		}
		cfg.ResponseJSONSchema, cfg.ProtoResponseJSONSchema = cfg.ProtoResponseJSONSchema, nil
	}
	if cfg.ProtoResponseModalities != nil {
		if cfg.ResponseModalities != nil {
			return nil, fmt.Errorf("gemini inbound: duplicate responseModalities")
		}
		cfg.ResponseModalities, cfg.ProtoResponseModalities = cfg.ProtoResponseModalities, nil
	}
	return cfg, nil
}

// answerSchema is the schema of the answer as JSON Schema. responseSchema is in
// Gemini's own dialect, which no other provider reads.
func (cfg *geminiGenerationConfig) answerSchema() json.RawMessage {
	switch {
	case isSet(cfg.ResponseJSONSchema):
		return cfg.ResponseJSONSchema
	case isSet(cfg.ResponseSchema):
		return genaifmt.AnswerJSONSchema(cfg.ResponseSchema)
	}
	return nil
}

// formatBefore is the format that went out before the schema was rewritten or,
// for a responseJsonSchema, was carried over at all.
func (cfg *geminiGenerationConfig) formatBefore() *models.ResponseFormat {
	if len(cfg.ResponseSchema) == 0 {
		return &models.ResponseFormat{Type: "json_object"}
	}
	schema, _ := json.Marshal(map[string]json.RawMessage{"name": json.RawMessage(`"response"`), "schema": cfg.ResponseSchema})
	return &models.ResponseFormat{Type: "json_schema", JSONSchema: schema}
}

func isSet(raw json.RawMessage) bool { return len(raw) > 0 && string(raw) != "null" }

// safetySettings is read under either spelling, and refused under both.
func (r *geminiRequest) safetySettings() ([]json.RawMessage, error) {
	if r.ProtoSafetySettings != nil {
		if r.SafetySettings != nil {
			return nil, fmt.Errorf("gemini inbound: duplicate safetySettings")
		}
		return r.ProtoSafetySettings, nil
	}
	return r.SafetySettings, nil
}

// cachedContent is read under either spelling, and refused under both.
func (r *geminiRequest) cachedContent() (string, error) {
	if r.ProtoCachedContent != "" {
		if r.CachedContent != "" {
			return "", fmt.Errorf("gemini inbound: duplicate cachedContent")
		}
		return r.ProtoCachedContent, nil
	}
	return r.CachedContent, nil
}

const maxPartNestingDepth = 32

// foldProtoParts moves each part's fields read under protobuf names onto the
// JSON-name fields the conversion reads, across contents, systemInstruction,
// and nested functionResponse parts.
func (r *geminiRequest) foldProtoParts(system *geminiContent) error {
	if system != nil {
		if err := foldParts(system.Parts, 0); err != nil {
			return err
		}
	}
	for i := range r.Contents {
		if err := foldParts(r.Contents[i].Parts, 0); err != nil {
			return err
		}
	}
	return nil
}

func foldParts(parts []geminiPart, depth int) error {
	if depth > maxPartNestingDepth {
		return fmt.Errorf("gemini inbound: nested parts exceed maximum depth")
	}
	for i := range parts {
		p := &parts[i]
		if p.ProtoInlineData != nil {
			if p.InlineData != nil {
				return fmt.Errorf("gemini inbound: duplicate inlineData")
			}
			p.InlineData, p.ProtoInlineData = p.ProtoInlineData, nil
		}
		if p.InlineData != nil && p.InlineData.ProtoMimeType != "" {
			if p.InlineData.MimeType != "" {
				return fmt.Errorf("gemini inbound: duplicate mimeType")
			}
			p.InlineData.MimeType, p.InlineData.ProtoMimeType = p.InlineData.ProtoMimeType, ""
		}
		if p.ProtoFileData != nil {
			if p.FileData != nil {
				return fmt.Errorf("gemini inbound: duplicate fileData")
			}
			p.FileData, p.ProtoFileData = p.ProtoFileData, nil
		}
		if p.FileData != nil {
			if p.FileData.ProtoMimeType != "" {
				if p.FileData.MimeType != "" {
					return fmt.Errorf("gemini inbound: duplicate mimeType")
				}
				p.FileData.MimeType, p.FileData.ProtoMimeType = p.FileData.ProtoMimeType, ""
			}
			if p.FileData.ProtoFileURI != "" {
				if p.FileData.FileURI != "" {
					return fmt.Errorf("gemini inbound: duplicate fileUri")
				}
				p.FileData.FileURI, p.FileData.ProtoFileURI = p.FileData.ProtoFileURI, ""
			}
		}
		if p.ProtoFunctionCall != nil {
			if p.FunctionCall != nil {
				return fmt.Errorf("gemini inbound: duplicate functionCall")
			}
			p.FunctionCall, p.ProtoFunctionCall = p.ProtoFunctionCall, nil
		}
		if p.ProtoFunctionResponse != nil {
			if p.FunctionResponse != nil {
				return fmt.Errorf("gemini inbound: duplicate functionResponse")
			}
			p.FunctionResponse, p.ProtoFunctionResponse = p.ProtoFunctionResponse, nil
		}
		if p.FunctionResponse != nil && len(p.FunctionResponse.Parts) > 0 {
			if err := foldParts(p.FunctionResponse.Parts, depth+1); err != nil {
				return err
			}
		}
		if p.ProtoExecutableCode != nil {
			if p.ExecutableCode != nil {
				return fmt.Errorf("gemini inbound: duplicate executableCode")
			}
			p.ExecutableCode, p.ProtoExecutableCode = p.ProtoExecutableCode, nil
		}
		if p.ProtoCodeExecutionResult != nil {
			if p.CodeExecutionResult != nil {
				return fmt.Errorf("gemini inbound: duplicate codeExecutionResult")
			}
			p.CodeExecutionResult, p.ProtoCodeExecutionResult = p.ProtoCodeExecutionResult, nil
		}
	}
	return nil
}

// ── Outbound response types ─────────────────────────────────────────────────

type geminiResponse struct {
	Candidates    []geminiCandidate    `json:"candidates,omitempty"`
	UsageMetadata *geminiUsageMetadata `json:"usageMetadata,omitempty"`
	ModelVersion  string               `json:"modelVersion,omitempty"`
}

type geminiCandidate struct {
	Content      geminiContent `json:"content"`
	FinishReason string        `json:"finishReason,omitempty"`
}

type geminiUsageMetadata struct {
	PromptTokenCount        int `json:"promptTokenCount"`
	CachedContentTokenCount int `json:"cachedContentTokenCount,omitempty"`
	CandidatesTokenCount    int `json:"candidatesTokenCount"`
	ThoughtsTokenCount      int `json:"thoughtsTokenCount,omitempty"`
	TotalTokenCount         int `json:"totalTokenCount"`
}

// usageMetadata tells a Gemini client what the answer used. As in Gemini's own
// answers, the prompt count includes what came from the provider's cache.
func usageMetadata(u *models.Usage) *geminiUsageMetadata {
	cp := *u
	cp.ParseDetails()
	return &geminiUsageMetadata{
		PromptTokenCount:        cp.PromptTokens,
		CachedContentTokenCount: max(cp.CachedTokens(), cp.PromptDetails.CachedTokens),
		CandidatesTokenCount:    cp.CompletionTokens,
		ThoughtsTokenCount:      cp.CompletionDetails.ReasoningTokens,
		TotalTokenCount:         cp.TotalTokens,
	}
}

type geminiErrorResponse struct {
	Error geminiErrorDetail `json:"error"`
}

type geminiErrorDetail struct {
	Code    int              `json:"code"`
	Message string           `json:"message"`
	Status  string           `json:"status"`
	Details []map[string]any `json:"details,omitempty"`
}

// KnownRequestFields returns the JSON keys a generateContent body defines, so a
// caller's own additions can be told apart from the spec's fields. Derived from
// geminiRequest, so it cannot drift from it.
var KnownRequestFields = sync.OnceValue(func() map[string]struct{} {
	return models.JSONFieldNames(geminiRequest{})
})
