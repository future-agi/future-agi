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

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// ── Inbound request types ───────────────────────────────────────────────────

type geminiRequest struct {
	Contents               []geminiContent              `json:"contents"`
	SystemInstruction      *geminiContent               `json:"systemInstruction,omitempty"`
	ProtoSystemInstruction *geminiContent               `json:"system_instruction,omitempty"`
	GenerationConfig       *geminiGenerationConfig      `json:"generationConfig,omitempty"`
	Tools                  []map[string]json.RawMessage `json:"tools,omitempty"`
	ToolConfig             *geminiToolConfig            `json:"toolConfig,omitempty"`
	ProtoToolConfig        *geminiToolConfig            `json:"tool_config,omitempty"`
	SafetySettings         []json.RawMessage            `json:"safetySettings,omitempty"`
	CachedContent          string                       `json:"cachedContent,omitempty"`
}

type geminiContent struct {
	Role  string       `json:"role,omitempty"`
	Parts []geminiPart `json:"parts"`
}

// The Proto* fields are read from requests only; responses never set them.
type geminiPart struct {
	Text                  string              `json:"text,omitempty"`
	InlineData            *geminiInlineData   `json:"inlineData,omitempty"`
	FileData              *geminiFileData     `json:"fileData,omitempty"`
	FunctionCall          *geminiFunctionCall `json:"functionCall,omitempty"`
	ProtoFunctionCall     *geminiFunctionCall `json:"function_call,omitempty"`
	FunctionResponse      *geminiFuncResponse `json:"functionResponse,omitempty"`
	ProtoFunctionResponse *geminiFuncResponse `json:"function_response,omitempty"`
}

type geminiInlineData struct {
	MimeType string `json:"mimeType"`
	Data     string `json:"data"`
}

type geminiFileData struct {
	MimeType string `json:"mimeType"`
	FileURI  string `json:"fileUri"`
}

type geminiFunctionCall struct {
	Name string          `json:"name"`
	Args json.RawMessage `json:"args"`
}

type geminiFuncResponse struct {
	Name     string          `json:"name"`
	Response json.RawMessage `json:"response"`
}

type geminiGenerationConfig struct {
	Temperature        *float64        `json:"temperature,omitempty"`
	TopP               *float64        `json:"topP,omitempty"`
	TopK               *float64        `json:"topK,omitempty"`
	MaxOutputTokens    *int            `json:"maxOutputTokens,omitempty"`
	CandidateCount     *int            `json:"candidateCount,omitempty"`
	StopSequences      []string        `json:"stopSequences,omitempty"`
	ResponseMimeType   string          `json:"responseMimeType,omitempty"`
	ResponseSchema     json.RawMessage `json:"responseSchema,omitempty"`
	ResponseModalities []string        `json:"responseModalities,omitempty"`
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

// foldProtoParts moves each part's function call and function response read
// under its protobuf name onto the JSON-name field the conversion reads.
func (r *geminiRequest) foldProtoParts() error {
	for i := range r.Contents {
		for j := range r.Contents[i].Parts {
			p := &r.Contents[i].Parts[j]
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
		}
	}
	return nil
}

// ── Outbound response types ─────────────────────────────────────────────────

type geminiResponse struct {
	Candidates    []geminiCandidate    `json:"candidates"`
	UsageMetadata *geminiUsageMetadata `json:"usageMetadata,omitempty"`
	ModelVersion  string               `json:"modelVersion,omitempty"`
}

type geminiCandidate struct {
	Content      geminiContent `json:"content"`
	FinishReason string        `json:"finishReason,omitempty"`
}

type geminiUsageMetadata struct {
	PromptTokenCount     int `json:"promptTokenCount"`
	CandidatesTokenCount int `json:"candidatesTokenCount"`
	TotalTokenCount      int `json:"totalTokenCount"`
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
