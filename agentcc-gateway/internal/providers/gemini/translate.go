package gemini

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"mime"
	"net/http"
	"net/netip"
	"regexp"
	"slices"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/futureagi/agentcc-gateway/internal/genaifmt"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
	anthropictrans "github.com/futureagi/agentcc-gateway/internal/translation/anthropic"
)

// --- Gemini native types ---

type geminiRequest struct {
	Contents          []geminiContent          `json:"contents"`
	SystemInstruction *geminiContent           `json:"systemInstruction,omitempty"`
	GenerationConfig  *geminiGenerationConfig  `json:"generationConfig,omitempty"`
	Tools             []geminiToolDeclarations `json:"tools,omitempty"`
	ToolConfig        *geminiToolConfig        `json:"toolConfig,omitempty"`
}

type geminiToolConfig struct {
	FunctionCallingConfig *geminiFunctionCallingConfig `json:"functionCallingConfig,omitempty"`
}

type geminiFunctionCallingConfig struct {
	Mode                 string   `json:"mode"`
	AllowedFunctionNames []string `json:"allowedFunctionNames,omitempty"`
}

type geminiContent struct {
	Role  string       `json:"role,omitempty"`
	Parts []geminiPart `json:"parts"`

	// The functionCall and functionResponse parts among Parts. Only
	// appendOrMergeContent keeps them, so that it need not count the parts of a
	// long turn again for each message.
	calls, results int
}

// countCalls sets calls and results from the parts.
func (c *geminiContent) countCalls() {
	c.calls, c.results = 0, 0
	for _, part := range c.Parts {
		if part.FunctionCall != nil {
			c.calls++
		}
		if part.FunctionResponse != nil {
			c.results++
		}
	}
}

// merge adds the parts of other to the end of c.
func (c *geminiContent) merge(other geminiContent) {
	c.Parts = append(c.Parts, other.Parts...)
	c.calls += other.calls
	c.results += other.results
}

type geminiPart struct {
	Text             string              `json:"text,omitempty"`
	Thought          bool                `json:"thought,omitempty"`
	ThoughtSignature string              `json:"thoughtSignature,omitempty"`
	InlineData       *geminiInlineData   `json:"inlineData,omitempty"`
	FileData         *geminiFileData     `json:"fileData,omitempty"`
	FunctionCall     *geminiFunctionCall `json:"functionCall,omitempty"`
	FunctionResponse *geminiFuncResponse `json:"functionResponse,omitempty"`
}

func (part geminiPart) hasData() bool {
	return part.Text != "" ||
		part.InlineData != nil ||
		part.FileData != nil ||
		part.FunctionCall != nil ||
		part.FunctionResponse != nil
}

// MarshalJSON rejects parts without a populated Gemini data oneof field, which
// omitempty would otherwise serialize as {} and trigger Vertex/Gemini 400s.
func (part geminiPart) MarshalJSON() ([]byte, error) {
	if !part.hasData() {
		return nil, errors.New("gemini: refusing to marshal empty content part")
	}
	type geminiPartAlias geminiPart
	return json.Marshal(geminiPartAlias(part))
}

// toolCallIDDelim separates the synthetic tool_call.id ("call_<hex>") from the
// base64 thoughtSignature Gemini returned on the corresponding part. The
// signature has to round-trip back to Gemini verbatim on the next request
// or thinking-enabled tool calling 400s with "missing thought_signature".
// The OpenAI ToolCall struct has no extension slot, so we smuggle it through
// the only string field the client is guaranteed to preserve: the id.
//
// Because the signature rides on the id, the id is no longer a clean
// identifier: the client echoes it back as tool_call_id on the tool-result
// message. Anywhere we read the id we must split it back apart — recover the
// signature for the assistant turn (see toolCallIDSignature), and strip it off
// before using the id as a Gemini functionResponse.Name (see toolCallIDName),
// otherwise the next turn sends "call_<hex>::sig::<sig>" as the function name and
// Gemini rejects it because it no longer matches the functionCall name.
//
// The id has two forms. The current one uses only letters, digits, "_" and "-"
// ("call_<hex>-sig-<base64url signature>"), the characters an Anthropic
// tool_use id may hold (^[a-zA-Z0-9_-]+$): a client of the Anthropic Messages
// route may sanitize or reject an id with ":", "+", "/" or "=" in it, which
// loses the signature. The legacy form, "call_<hex>::sig::<signature>", is still
// read, for conversations whose earlier turns carry it, and is written only for
// a signature that is not canonical padded base64.
const toolCallIDDelim = "::sig::"

// toolCallIDSafeDelim separates the id from a base64url signature.
const toolCallIDSafeDelim = "-sig-"

var (
	// plainToolCallID is the id models.NewToolCallID makes.
	plainToolCallID = regexp.MustCompile(`^call_[0-9a-f]{16}$`)
	// safeSigToolCallID is plainToolCallID plus a base64url signature.
	safeSigToolCallID = regexp.MustCompile(`^(call_[0-9a-f]{16})-sig-([A-Za-z0-9_-]+)$`)
	// stdBase64 is canonical padded standard base64.
	stdBase64 = regexp.MustCompile(`^[A-Za-z0-9+/]+={0,2}$`)
)

// packToolCallID attaches a thoughtSignature to a synthetic tool_call id. With
// no signature the id is returned unchanged.
func packToolCallID(id, signature string) string {
	if signature == "" {
		return id
	}
	if plainToolCallID.MatchString(id) && len(signature)%4 == 0 && stdBase64.MatchString(signature) {
		safe := strings.NewReplacer("+", "-", "/", "_").Replace(strings.TrimRight(signature, "="))
		return id + toolCallIDSafeDelim + safe
	}
	return id + toolCallIDDelim + signature
}

// toolCallIDSignature recovers the base64 thoughtSignature smuggled into a
// synthetic tool_call id, or "" if none was packed in.
func toolCallIDSignature(id string) string {
	if m := safeSigToolCallID.FindStringSubmatch(id); m != nil {
		std := strings.NewReplacer("-", "+", "_", "/").Replace(m[2])
		if pad := (4 - len(std)%4) % 4; pad < 3 {
			std += strings.Repeat("=", pad)
		}
		return std
	}
	if idx := strings.Index(id, toolCallIDDelim); idx != -1 {
		return id[idx+len(toolCallIDDelim):]
	}
	return ""
}

// toolCallIDName strips the smuggled thoughtSignature suffix off a tool_call
// id, yielding the original identifier ("call_<hex>"). Safe on ids that never
// carried a signature — they pass through unchanged.
func toolCallIDName(id string) string {
	if m := safeSigToolCallID.FindStringSubmatch(id); m != nil {
		return m[1]
	}
	if idx := strings.Index(id, toolCallIDDelim); idx != -1 {
		return id[:idx]
	}
	return id
}

// dummyThoughtSignature is Google's documented fallback sentinel for
// functionCall parts whose original thoughtSignature is unavailable (for
// example, when a client rewrites tool_call ids, replays synthetic history, or
// routes a prior turn from another provider). Both the Gemini API and Vertex AI
// recognize this literal value and skip strict signature validation.
const dummyThoughtSignature = "skip_thought_signature_validator"

// IsSignedToolCallID reports whether a tool_call id carries a thoughtSignature
// this adapter packed into it (packToolCallID), in either form: the base64url
// "-sig-" form or the legacy "::sig::" form. Routing uses it to tell tool
// history the native adapter can restore from history it cannot.
func IsSignedToolCallID(id string) bool {
	return toolCallIDSignature(id) != ""
}

// ExtraContentThoughtSignature extracts a non-empty thought_signature from a
// tool call's OpenAI-compatible extra_content.google.thought_signature payload.
func ExtraContentThoughtSignature(raw json.RawMessage) string {
	if len(raw) == 0 {
		return ""
	}
	var extra struct {
		Google struct {
			ThoughtSignature string `json:"thought_signature"`
		} `json:"google"`
	}
	if json.Unmarshal(raw, &extra) != nil {
		return ""
	}
	return strings.TrimSpace(extra.Google.ThoughtSignature)
}

type geminiFileData struct {
	MimeType string `json:"mimeType"`
	FileURI  string `json:"fileUri"`
}

type geminiInlineData struct {
	MimeType string `json:"mimeType"`
	Data     string `json:"data"`
}

type geminiFunctionCall struct {
	id   string          // of the caller, not sent: see orderResults
	Name string          `json:"name"`
	Args json.RawMessage `json:"args"`
}

// arguments are those of a call that Gemini made, as JSON. It leaves out args when there
// are none.
func (c *geminiFunctionCall) arguments() string {
	if len(c.Args) == 0 || string(c.Args) == "null" {
		return "{}"
	}
	return string(c.Args)
}

type geminiFuncResponse struct {
	id       string          // of the call that it answers, not sent
	given    string          // the name that the caller gave with it, not sent
	Name     string          `json:"name"`
	Response json.RawMessage `json:"response"`
	Parts    []geminiPart    `json:"parts,omitempty"`
}

type geminiGenerationConfig struct {
	Temperature        *float64              `json:"temperature,omitempty"`
	TopP               *float64              `json:"topP,omitempty"`
	MaxOutputTokens    *int                  `json:"maxOutputTokens,omitempty"`
	StopSequences      []string              `json:"stopSequences,omitempty"`
	Seed               *int                  `json:"seed,omitempty"`
	ResponseMimeType   string                `json:"responseMimeType,omitempty"`
	ResponseSchema     json.RawMessage       `json:"responseSchema,omitempty"`
	ResponseJSONSchema json.RawMessage       `json:"responseJsonSchema,omitempty"`
	ResponseModalities []string              `json:"responseModalities,omitempty"`
	SpeechConfig       *geminiSpeechConfig   `json:"speechConfig,omitempty"`
	ThinkingConfig     *geminiThinkingConfig `json:"thinkingConfig,omitempty"`
}

// geminiThinkingConfig controls Gemini "thinking". includeThoughts MUST be
// true for the model to return thought summaries (otherwise it reasons
// internally but returns nothing). thinkingLevel (low|medium|high|minimal) is
// the Gemini 3.x knob; thinkingBudget (token count) is the 2.5-era knob, kept
// backwards-compatible on 3.x. Set at most one of level/budget.
type geminiThinkingConfig struct {
	IncludeThoughts bool   `json:"includeThoughts,omitempty"`
	ThinkingLevel   string `json:"thinkingLevel,omitempty"`
	ThinkingBudget  *int   `json:"thinkingBudget,omitempty"`
}

type geminiSpeechConfig struct {
	VoiceConfig *geminiVoiceConfig `json:"voiceConfig,omitempty"`
}

type geminiVoiceConfig struct {
	PrebuiltVoiceConfig *geminiPrebuiltVoiceConfig `json:"prebuiltVoiceConfig,omitempty"`
}

type geminiPrebuiltVoiceConfig struct {
	VoiceName string `json:"voiceName"`
}

// geminiToolDeclarations is one entry of Gemini's tools array. Besides the
// caller's own functions it carries the tools Gemini runs itself, each as the
// caller wrote it: googleSearchRetrieval takes a retrieval config, and a
// re-marshalled empty struct would drop it.
type geminiToolDeclarations struct {
	FunctionDeclarations  []geminiFuncDecl `json:"functionDeclarations,omitempty"`
	GoogleSearch          json.RawMessage  `json:"googleSearch,omitempty"`
	GoogleSearchRetrieval json.RawMessage  `json:"googleSearchRetrieval,omitempty"`
	URLContext            json.RawMessage  `json:"urlContext,omitempty"`
	CodeExecution         json.RawMessage  `json:"codeExecution,omitempty"`
}

// geminiServerTools maps the key a caller writes in an OpenAI-shaped tools
// entry to the field Gemini expects. Both spellings are accepted: the Google
// SDKs use camelCase and the OpenAI-compatible clients use snake_case, and a
// caller moving between them should not have to care.
// Keyed by the canonical name models.Tool.Capability returns, so the spelling
// a caller used is already resolved before this is consulted — and the policy
// that approved the request resolved it the same way.
var geminiServerTools = map[string]func(*geminiToolDeclarations, json.RawMessage){
	"google_search":           func(d *geminiToolDeclarations, v json.RawMessage) { d.GoogleSearch = v },
	"google_search_retrieval": func(d *geminiToolDeclarations, v json.RawMessage) { d.GoogleSearchRetrieval = v },
	"url_context":             func(d *geminiToolDeclarations, v json.RawMessage) { d.URLContext = v },
	"code_execution":          func(d *geminiToolDeclarations, v json.RawMessage) { d.CodeExecution = v },
}

// emptyToolConfig is what a tool named by type alone carries: the caller asked
// for the tool and configured nothing.
var emptyToolConfig = json.RawMessage(`{}`)

// serverTool reads a provider-executed tool out of one tools entry.
//
// The entry's identity comes from models.Tool.Capability, the same answer the
// tool-policy plugin enforces against. Deriving it here instead is how a
// policy came to approve one capability while this forwarded another.
func serverTool(tool models.Tool) (key string, config json.RawMessage, ok bool) {
	key = tool.Capability()
	// An application can call a tool of its own as Gemini calls one of these.
	if _, named := geminiServerTools[key]; !named || !tool.NamesBuiltinCapability() {
		return "", nil, false
	}
	config = emptyToolConfig
	if len(tool.Raw) > 0 {
		var fields map[string]json.RawMessage
		if json.Unmarshal(tool.Raw, &fields) == nil {
			// The caller wrote one spelling; key is the canonical one.
			for field, v := range fields {
				if models.CanonicalCapability(field) == key {
					config = v
					break
				}
			}
		}
	}
	return key, config, true
}

// UnsupportedToolError names a tool entry this provider cannot serve.
//
// The alternative is to drop it, which is what used to happen: the request
// went upstream without the tool, the model answered as best it could, and the
// caller was billed for a reply that could not use the capability it asked
// for. A tool is a capability, not a hint.
func UnsupportedToolError() *models.APIError {
	return models.ErrToolRefusal("unsupported_tool",
		"gemini does not support an entry in tools. Supported: a function tool, google_search, "+
			"google_search_retrieval, url_context, code_execution.")
}

// toolName is what to call a tools entry in a message to its caller.
func toolName(tool models.Tool) string {
	if tool.Type != "" {
		return tool.Type
	}
	if len(tool.Raw) > 0 {
		var fields map[string]json.RawMessage
		if json.Unmarshal(tool.Raw, &fields) == nil {
			for k := range fields {
				return k
			}
		}
	}
	return "the tool entry"
}

// RejectUnsupportedTools refuses a request that would reach Gemini with no
// tools at all, and lets one through that keeps some.
//
// Refusing every unservable entry would break a configuration the gateway
// offers: a model alias or a failover group can span providers, and a caller
// who sends one provider's server tool alongside their own functions would
// have the whole request fail on whichever member is Gemini. 400 is not a
// failover status, so there would be no falling through to the next provider
// either. When something survives, the model still has a tool to work with
// and the dropped entries are logged.
//
// Nothing surviving is the case worth failing on: the request would go
// upstream with no tools, and the model would answer as if the capability had
// never been asked for. That is what a caller pays for and cannot see.
//
// Kept apart from translateRequest, which refuses only content that it cannot
// translate: the tools are checked before a request waits for its slot.
func RejectUnsupportedTools(tools []models.Tool) *models.APIError {
	return rejectUnsupportedTools(tools, true)
}

func rejectUnsupportedTools(tools []models.Tool, warnMixed bool) *models.APIError {
	served := 0
	for _, tool := range tools {
		if tool.IsFunction() {
			served++
			continue
		}
		if _, _, ok := serverTool(tool); ok {
			served++
		}
	}

	switch {
	case served == len(tools):
		return nil
	case served == 0 && common.OnlyCustomTools(tools):
		return common.ErrNoCustomTools("gemini")
	case served == 0:
		return UnsupportedToolError()
	case warnMixed:
		slog.Warn("gemini: tool entries this provider cannot serve were left out of the request",
			"dropped", len(tools)-served, "kept", served)
	}
	return nil
}

type geminiFuncDecl struct {
	Name                 string          `json:"name"`
	Description          string          `json:"description,omitempty"`
	ParametersJSONSchema json.RawMessage `json:"parametersJsonSchema,omitempty"`
}

type geminiResponse struct {
	Candidates []geminiCandidate `json:"candidates"`
	// PromptFeedback.BlockReason is set when the prompt itself was blocked:
	// no candidate is generated and usageMetadata counts the prompt only.
	PromptFeedback *geminiPromptFeedback `json:"promptFeedback,omitempty"`
	UsageMetadata  *geminiUsageMetadata  `json:"usageMetadata,omitempty"`
	ModelVersion   string                `json:"modelVersion,omitempty"`
}

type geminiPromptFeedback struct {
	BlockReason string `json:"blockReason,omitempty"`
}

type geminiCandidate struct {
	Content      geminiContent `json:"content"`
	FinishReason string        `json:"finishReason,omitempty"`
	// GroundingMetadata is the candidate's grounding (Google Search or
	// Maps), kept as sent: translateResponse meters it (groundingUsage) and
	// hands it to the caller unmodified (groundingAnnotations).
	GroundingMetadata json.RawMessage `json:"groundingMetadata,omitempty"`
}

// geminiGroundingMetadata is what googleSearch returns beside the text: the
// sources the answer is grounded in. Without it a grounded answer arrives with
// no way to see where it came from, which is the whole reason for asking.
type geminiGroundingMetadata struct {
	GroundingChunks []geminiGroundingChunk `json:"groundingChunks,omitempty"`
}

type geminiGroundingChunk struct {
	Web *geminiGroundingWeb `json:"web,omitempty"`
}

type geminiGroundingWeb struct {
	URI   string `json:"uri,omitempty"`
	Title string `json:"title,omitempty"`
}

// urlCitation is OpenAI's own annotation shape, which is what its web-search
// responses use and therefore what a client already knows how to read. The
// anthropic provider builds the same shape from its web_search citations; a
// third provider needing it should move this to a shared package.
type urlCitation struct {
	Type        string          `json:"type"`
	URLCitation urlCitationBody `json:"url_citation"`
}

type urlCitationBody struct {
	StartIndex int    `json:"start_index"`
	EndIndex   int    `json:"end_index"`
	URL        string `json:"url"`
	Title      string `json:"title,omitempty"`
}

// groundingCitations maps the grounded web sources onto the message text, as
// OpenAI url_citation annotations.
//
// Gemini reports which span each source supports separately, in
// groundingSupports. That is not mapped: a source here spans the whole answer,
// which is true but coarser than Gemini knows. Narrowing it is worth doing
// when a caller needs the spans.
func groundingCitations(raw json.RawMessage, textLen int) []urlCitation {
	if len(raw) == 0 || string(raw) == "null" {
		return nil
	}
	var meta geminiGroundingMetadata
	if err := json.Unmarshal(raw, &meta); err != nil || len(meta.GroundingChunks) == 0 {
		return nil
	}
	citations := make([]urlCitation, 0, len(meta.GroundingChunks))
	for _, chunk := range meta.GroundingChunks {
		if chunk.Web == nil || chunk.Web.URI == "" {
			continue
		}
		citations = append(citations, urlCitation{
			Type: "url_citation",
			URLCitation: urlCitationBody{
				EndIndex: textLen,
				URL:      chunk.Web.URI,
				Title:    chunk.Web.Title,
			},
		})
	}
	return citations
}

type geminiUsageMetadata struct {
	CachedContentTokenCount *int `json:"cachedContentTokenCount,omitempty"`
	PromptTokenCount        *int `json:"promptTokenCount"`
	CandidatesTokenCount    *int `json:"candidatesTokenCount"`
	// Gemini reports thinking tokens separately from candidatesTokenCount but
	// bills them as output. Fold them into CompletionTokens so thinking-on runs
	// aren't under-billed (OpenAI's completion_tokens includes reasoning too).
	ThoughtsTokenCount      int `json:"thoughtsTokenCount"`
	TotalTokenCount         int `json:"totalTokenCount"`
	ToolUsePromptTokenCount int `json:"toolUsePromptTokenCount"`
}

type geminiErrorResponse struct {
	Error geminiErrorDetail `json:"error"`
}

type geminiErrorDetail struct {
	Code    int    `json:"code"`
	Message string `json:"message"`
	Status  string `json:"status"`
}

// --- Translation functions ---

// translateRequest is req in Gemini's shape, and the model it goes to. The error is
// the refusal of content that Gemini cannot be sent.
func translateRequest(req *models.ChatCompletionRequest) (*geminiRequest, string, error) {
	gr := &geminiRequest{}

	model := resolveModelName(req.Model)

	// MessagesFor leaves the files in tool results out of this form.
	if req.AsBefore {
		for _, msg := range req.Messages {
			if err := rejectOpaqueFileIDs(msg.Content); err != nil {
				return nil, "", err
			}
		}
	}
	messages := models.MessagesFor(models.RouteGemini, req)
	if !takesResultMedia(model) {
		messages = common.PicturesAfterToolResults(messages, func(part json.RawMessage) bool {
			media, err := resultMedia(slices.Concat([]byte("["), part, []byte("]")))
			// A refused part moves too, so that translating it below returns the error.
			return err != nil || len(media) > 0
		})
	}

	// Map each tool_call id -> its function name from the assistant turns. A
	// tool-result message may omit `name` (the OpenAI spec only requires
	// tool_call_id), yet Gemini still needs functionResponse.Name to match the
	// originating functionCall.Name. Hence the established id->name fallback.
	// Some servers use an id again in a later turn: then it is the latest call before
	// the result that counts.
	toolCallNames := make(map[string]string)
	noteCalls := func(msg models.Message) {
		for _, tc := range msg.ToolCalls {
			if tc.ID != "" {
				toolCallNames[tc.ID] = tc.Function.Name
			}
		}
	}
	for _, msg := range messages {
		noteCalls(msg)
	}

	// Hoist only leading system messages into systemInstruction so mid-conversation
	// system messages stay inline and preserve Gemini/Vertex implicit prompt caching
	// on the system prefix.
	var systemParts []geminiPart
	leadingSystem := true
	blankUser := false // the latest turn of the chat is a user's without content
	for _, msg := range messages {
		if msg.Role == "system" || msg.Role == "developer" {
			if leadingSystem {
				if err := rejectOpaqueFileIDs(msg.Content); err != nil {
					return nil, "", err
				}
				text := extractTextContent(msg.Content)
				if text != "" {
					systemParts = append(systemParts, geminiPart{Text: text})
				}
				continue
			}

			inlineParts, err := translateVisionContent(msg.Content)
			if err != nil {
				return nil, "", err
			}
			if len(inlineParts) == 0 {
				if text := extractTextContent(msg.Content); text != "" {
					inlineParts = []geminiPart{{Text: text}}
				}
			}
			inlineParts = filterUsableParts(inlineParts)
			if len(inlineParts) == 0 {
				continue
			}

			// Joins a preceding text user turn; a functionResponse turn stays
			// on its own (see appendOrMergeContent).
			appendOrMergeContent(gr, geminiContent{
				Role:  "user",
				Parts: inlineParts,
			}, false)
			continue
		}

		leadingSystem = false
		noteCalls(msg)
		gc, err := translateMessage(msg, toolCallNames)
		if err != nil {
			return nil, "", err
		}
		gc.Parts = filterUsableParts(gc.Parts)
		if blankUser = len(gc.Parts) == 0 && gc.Role == "user"; len(gc.Parts) == 0 {
			continue
		}

		appendOrMergeContent(gr, gc, msg.Role == "tool")
	}

	for i := 1; i < len(gr.Contents); i++ {
		if gr.Contents[i].results > 1 && gr.Contents[i-1].calls > 1 {
			orderResults(gr.Contents[i-1].Parts, gr.Contents[i].Parts)
		}
	}

	// Gemini refuses a request without contents. A user turn that was dropped above
	// because it is blank stays the user's turn. A chat that ends with a turn of the
	// assistant goes out as it is (withUserTurn).
	if len(gr.Contents) == 0 || blankUser && gr.Contents[len(gr.Contents)-1].Role == "model" {
		gr.addMinimalUserTurn()
	}

	if len(systemParts) > 0 {
		gr.SystemInstruction = &geminiContent{Parts: systemParts}
	}

	// Build generation config.
	gc := &geminiGenerationConfig{
		Temperature: req.Temperature,
		TopP:        req.TopP,
	}

	if req.MaxTokens != nil {
		gc.MaxOutputTokens = req.MaxTokens
	} else if req.MaxCompletionTokens != nil {
		gc.MaxOutputTokens = req.MaxCompletionTokens
	}

	if models.GeminiTakesSeed(req) {
		gc.Seed = req.Seed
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
		gc.StopSequences = stops
	}

	// Handle response format (JSON mode / structured output).
	if req.ResponseFormat != nil {
		switch req.ResponseFormat.Type {
		case "json_object":
			gc.ResponseMimeType = "application/json"
		case "json_schema":
			gc.ResponseMimeType = "application/json"
			if len(req.ResponseFormat.JSONSchema) > 0 {
				// Extract the schema object from the json_schema wrapper.
				schema := req.ResponseFormat.JSONSchema
				var schemaWrapper struct {
					Schema json.RawMessage `json:"schema"`
				}
				if json.Unmarshal(schema, &schemaWrapper) == nil && len(schemaWrapper.Schema) > 0 {
					schema = schemaWrapper.Schema
				}
				if req.SchemaAsBefore || genaifmt.FitsResponseSchema(schema) {
					gc.ResponseSchema = schema
				} else {
					gc.ResponseJSONSchema = genaifmt.AnswerJSONSchema(schema)
				}
			}
		}
	}

	// Handle audio modalities: if the request has modalities containing "audio",
	// set responseModalities to ["AUDIO"] and configure speechConfig from the audio config.
	if hasAudioModality(req.Modalities) {
		gc.ResponseModalities = []string{"AUDIO"}
		if req.Audio != nil && req.Audio.Voice != "" {
			gc.SpeechConfig = &geminiSpeechConfig{
				VoiceConfig: &geminiVoiceConfig{
					PrebuiltVoiceConfig: &geminiPrebuiltVoiceConfig{
						VoiceName: mapVoiceToGemini(req.Audio.Voice),
					},
				},
			}
		}
	}

	// Thinking is opt-in: a caller enables Gemini thought summaries by passing
	// `thinking_budget` (int tokens) or `reasoning_effort` (low|medium|high).
	// includeThoughts is REQUIRED for summaries to be returned. Callers that
	// pass neither are unaffected — no thinkingConfig, no added latency/cost.
	// Omit thought summaries on Messages calls to Gemini 3 text models so a
	// thinking part does not commit the SSE stream early and disable retries.
	includeThoughts := !(req.TranslatedFrom == "anthropic" && anthropictrans.IsGemini3TextModel(req.Model))
	if tc := buildThinkingConfig(req.Extra, includeThoughts); tc != nil {
		fitLevel(tc, model, false)
		gc.ThinkingConfig = tc
	}

	gr.GenerationConfig = gc

	// Translate tools. A tool Gemini runs itself goes in its own entry of the
	// tools array, beside the entry holding the caller's functions.
	var decls []geminiFuncDecl
	strictDecls := 0
	if len(req.Tools) > 0 {
		var serverTools []geminiToolDeclarations
		for _, t := range req.Tools {
			if t.IsFunction() {
				params := t.Function.Parameters
				if t.Function.Strict != nil && *t.Function.Strict {
					strictDecls++
				} else {
					params, _ = req.GeminiTool(params)
				}
				decls = append(decls, geminiFuncDecl{
					Name:                 t.Function.Name,
					Description:          t.Function.Description,
					ParametersJSONSchema: params,
				})
				continue
			}
			// Anything left that is not a tool Gemini runs itself has already
			// been refused by RejectUnsupportedTools.
			key, config, ok := serverTool(t)
			if !ok {
				continue
			}
			var entry geminiToolDeclarations
			geminiServerTools[key](&entry, config)
			serverTools = append(serverTools, entry)
		}
		if len(decls) > 0 {
			gr.Tools = append(gr.Tools, geminiToolDeclarations{FunctionDeclarations: decls})
		}
		gr.Tools = append(gr.Tools, serverTools...)
	}

	// Translate tool_choice → toolConfig.functionCallingConfig.
	if len(req.ToolChoice) > 0 {
		if tc := translateToolChoice(req.ToolChoice); tc != nil {
			gr.ToolConfig = &geminiToolConfig{FunctionCallingConfig: tc}
		}
	}

	if len(decls) > 0 && strictDecls == len(decls) {
		if len(req.ToolChoice) == 0 || strings.TrimSpace(string(req.ToolChoice)) == "null" {
			gr.ToolConfig = &geminiToolConfig{FunctionCallingConfig: &geminiFunctionCallingConfig{Mode: "VALIDATED"}}
		} else if gr.ToolConfig != nil && gr.ToolConfig.FunctionCallingConfig.Mode == "AUTO" {
			gr.ToolConfig.FunctionCallingConfig.Mode = "VALIDATED"
		}
	}

	return gr, model, nil
}

// buildThinkingConfig derives a Gemini thinkingConfig from the opt-in request
// extras. Returns nil when the caller did not request thinking, leaving other
// Gemini traffic untouched. `thinking_budget` (int) maps to thinkingBudget;
// `reasoning_effort` (low|medium|high|minimal) maps to thinkingLevel; a
// canonical `thinking` object ({type, budget_tokens}) is honored when neither
// direct field is set. A zero budget always forces includeThoughts=false because
// Gemini rejects budget=0 combined with includeThoughts=true.
func buildThinkingConfig(extra map[string]json.RawMessage, includeThoughts bool) *geminiThinkingConfig {
	if extra == nil {
		return nil
	}
	tc := &geminiThinkingConfig{IncludeThoughts: includeThoughts}
	set := false
	exclude := false
	if raw, ok := extra["thinking_budget"]; ok {
		var n int
		if err := json.Unmarshal(raw, &n); err == nil {
			tc.ThinkingBudget = &n
			set = true
		}
	}
	if raw, ok := extra["reasoning_effort"]; ok && tc.ThinkingBudget == nil {
		var s string
		if err := json.Unmarshal(raw, &s); err == nil && s != "" {
			tc.ThinkingLevel = strings.ToLower(s)
			set = true
		}
	}
	// The canonical reasoning object carries the same effort knob and an
	// optional exclude flag used by Responses clients to suppress summaries.
	if raw, ok := extra["reasoning"]; ok && tc.ThinkingBudget == nil && tc.ThinkingLevel == "" {
		var obj struct {
			Effort  string `json:"effort"`
			Exclude *bool  `json:"exclude"`
		}
		if err := json.Unmarshal(raw, &obj); err == nil {
			if obj.Effort != "" {
				tc.ThinkingLevel = strings.ToLower(obj.Effort)
				set = true
			}
			if obj.Exclude != nil {
				exclude = *obj.Exclude
				if set || exclude {
					set = true
				}
			}
		}
	}
	if !set {
		if raw, ok := extra["thinking"]; ok {
			var obj struct {
				Type         string `json:"type"`
				BudgetTokens *int   `json:"budget_tokens"`
			}
			if err := json.Unmarshal(raw, &obj); err == nil {
				switch strings.ToLower(strings.TrimSpace(obj.Type)) {
				case "disabled":
					tc.ThinkingLevel = "none"
					tc.IncludeThoughts = false
					tc.ThinkingBudget = nil
					set = true
				case "enabled":
					tc.ThinkingBudget = nil
					if obj.BudgetTokens == nil {
						tc.ThinkingLevel = "medium"
					} else if *obj.BudgetTokens <= 0 {
						tc.ThinkingLevel = "none"
						tc.IncludeThoughts = false
					} else if *obj.BudgetTokens <= 2048 {
						tc.ThinkingLevel = "low"
					} else if *obj.BudgetTokens <= 12288 {
						tc.ThinkingLevel = "medium"
					} else {
						tc.ThinkingLevel = "high"
					}
					set = true
				case "adaptive":
					tc.ThinkingLevel = "medium"
					tc.ThinkingBudget = nil
					set = true
				}
			}
		}
	}
	if !set {
		return nil
	}
	if tc.ThinkingBudget != nil && *tc.ThinkingBudget == 0 {
		tc.IncludeThoughts = false
	}
	if exclude {
		tc.IncludeThoughts = false
	}
	return tc
}

func filterUsableParts(parts []geminiPart) []geminiPart {
	if len(parts) == 0 {
		return nil
	}
	usable := make([]geminiPart, 0, len(parts))
	for _, part := range parts {
		if part.hasData() {
			usable = append(usable, part)
		}
	}
	return usable
}

func hasAnyUsablePart(parts []geminiPart) bool {
	for _, part := range parts {
		if part.hasData() {
			return true
		}
	}
	return false
}

// appendOrMergeContent appends content to req.Contents, coalescing neighbouring
// turns with the same role, with one exception: a turn holding functionResponse
// parts takes no other parts. Gemini answers a request that ends in one user
// turn of functionResponse and text with 400 "Requests ending with a model turn
// are not supported", and accepts the same two as separate turns.
func appendOrMergeContent(req *geminiRequest, content geminiContent, isToolResult bool) {
	content.countCalls()
	if isToolResult {
		appendToolResult(req, content)
		return
	}
	if n := len(req.Contents); n > 0 && req.Contents[n-1].Role == content.Role && req.Contents[n-1].results == 0 {
		req.Contents[n-1].merge(content)
		return
	}
	req.Contents = append(req.Contents, content)
}

// appendToolResult adds a tool result to the turn answering the model's calls.
// Parallel results share that turn, and text already placed between a call and
// its result (a mid-conversation system message) stays behind the result. A
// result that no call is waiting for keeps its place.
func appendToolResult(req *geminiRequest, content geminiContent) {
	i := len(req.Contents)
	for i > 0 && req.Contents[i-1].Role == "user" && req.Contents[i-1].results == 0 {
		i--
	}
	switch {
	case i > 0 && req.Contents[i-1].results > 0 &&
		(i == len(req.Contents) || awaitsResults(req.Contents[:i])):
		req.Contents[i-1].merge(content)
	case i > 0 && req.Contents[i-1].calls > 0:
		req.Contents = slices.Insert(req.Contents, i, content)
	default:
		req.Contents = append(req.Contents, content)
	}
}

// orderResults puts the results of a turn into the order of the calls that they answer,
// and gives each the name of its call. Gemini takes results of one function in the order
// of its calls, and a caller sends them in any order, each with the id of its call. An id
// is not sent on: the v1 API and models before Gemini 3 do not have it. Of calls with one
// id, a result answers the one of the function that the caller named with it, or else the
// first that is still open. A result of no such call keeps its place.
func orderResults(calls, results []geminiPart) {
	type key struct{ id, name string }
	places, taken := make(map[key][]int, 2*len(calls)), make([]bool, len(calls))
	for i, part := range calls {
		if call := part.FunctionCall; call != nil && call.id != "" {
			places[key{call.id, ""}] = append(places[key{call.id, ""}], i)
			places[key{call.id, call.Name}] = append(places[key{call.id, call.Name}], i)
		}
	}
	type answer struct {
		place int
		part  geminiPart
	}
	var answers []answer
	var slots []int
	take := func(i int, of key) bool {
		for open := places[of]; len(open) > 0; open = places[of] {
			place := open[0]
			if places[of] = open[1:]; taken[place] {
				continue
			}
			taken[place], results[i].FunctionResponse.Name = true, calls[place].FunctionCall.Name
			answers, slots = append(answers, answer{place, results[i]}), append(slots, i)
			return true
		}
		return false
	}
	var rest []int // the results that name no function, or none that has a call with their id
	for i, part := range results {
		if result := part.FunctionResponse; result != nil && (result.given == "" || !take(i, key{result.id, result.given})) {
			rest = append(rest, i)
		}
	}
	for _, i := range rest {
		take(i, key{results[i].FunctionResponse.id, ""})
	}
	slices.Sort(slots)
	slices.SortFunc(answers, func(a, b answer) int { return a.place - b.place })
	for i, slot := range slots {
		results[slot] = answers[i].part
	}
}

// awaitsResults reports whether the result turn ending contents holds fewer
// results than the model turn before it made calls.
func awaitsResults(contents []geminiContent) bool {
	n := len(contents)
	return n >= 2 && contents[n-2].calls > contents[n-1].results
}

// takesResultMedia reports whether the model takes pictures inside a function
// response, as Gemini 3 and later models do. The others get them in a turn of
// their own. https://ai.google.dev/gemini-api/docs/function-calling
func takesResultMedia(model string) bool {
	_, version, ok := strings.Cut(strings.ToLower(model), "gemini-")
	return ok && version != "" && version[0] >= '3' && version[0] <= '9'
}

// resultMedia is the pictures and files in a tool result.
func resultMedia(content json.RawMessage) ([]geminiPart, error) {
	parts, err := translateVisionContent(content)
	if err != nil {
		return nil, err
	}
	return slices.DeleteFunc(parts, func(p geminiPart) bool { return p.InlineData == nil && p.FileData == nil }), nil
}

func translateMessage(msg models.Message, toolCallNames map[string]string) (geminiContent, error) {
	gc := geminiContent{
		Role: mapRoleToGemini(msg.Role),
	}

	// Handle tool result messages.
	if msg.Role == "tool" {
		text := extractTextContent(msg.Content)
		if models.HasMedia(msg) {
			text, _ = common.SplitMedia(msg.Content)
		}
		gc.Role = "user" // Gemini uses "user" role for function responses.

		// Gemini requires functionResponse.Name and it must match the
		// originating functionCall.Name. An OpenAI tool-result message may carry
		// the name in msg.Name, but the spec lets clients send only
		// tool_call_id. Resolve it the established way: prefer msg.Name, then
		// look the id up against the function names from the assistant turn's
		// tool_calls. Only as a last resort fall back to the id stem (with any
		// smuggled thoughtSignature suffix stripped) so we never emit
		// "call_<hex>::sig::<sig>" as the name.
		funcName := msg.Name
		if funcName == "" {
			funcName = toolCallNames[msg.ToolCallID]
		}
		if funcName == "" {
			funcName = toolCallIDName(msg.ToolCallID)
		}
		if funcName == "" {
			funcName = "unknown_function"
		}

		// Gemini reads "error" as the details of a failed call:
		// https://ai.google.dev/api/caching#FunctionResponse
		key := "result"
		if msg.IsError {
			key = "error"
		}
		media, err := resultMedia(msg.Content)
		if err != nil {
			return geminiContent{}, err
		}
		gc.Parts = []geminiPart{
			{
				FunctionResponse: &geminiFuncResponse{
					id:       msg.ToolCallID,
					given:    msg.Name,
					Name:     funcName,
					Response: json.RawMessage(fmt.Sprintf(`{"%s":%s}`, key, mustMarshal(text))),
					Parts:    media,
				},
			},
		}
		return gc, nil
	}

	// Handle assistant messages with tool calls.
	if msg.Role == "assistant" && len(msg.ToolCalls) > 0 {
		if err := rejectOpaqueFileIDs(msg.Content); err != nil {
			return geminiContent{}, err
		}
		for i, tc := range msg.ToolCalls {
			// Recover the thoughtSignature we smuggled through the id on the
			// outbound response (see translateResponse). Without a signature on
			// the first functionCall part, thinking-enabled Gemini 3+ models
			// reject the request with
			// "Function call is missing a thought_signature". Fall back to
			// Google's documented sentinel on the first functionCall part when
			// no signature is available; sibling parallel calls keep whatever
			// signature they carried (or none, matching Gemini's wire format).
			sig := toolCallIDSignature(tc.ID)
			if strings.TrimSpace(sig) == "" {
				sig = ExtraContentThoughtSignature(tc.ExtraContent)
			}
			if i == 0 && sig == "" {
				sig = dummyThoughtSignature
			}
			args := json.RawMessage(strings.TrimSpace(tc.Function.Arguments))
			if !json.Valid(args) || string(args) == "null" {
				args = json.RawMessage("{}")
			}
			gc.Parts = append(gc.Parts, geminiPart{
				ThoughtSignature: sig,
				FunctionCall: &geminiFunctionCall{
					id:   tc.ID,
					Name: tc.Function.Name,
					Args: args,
				},
			})
		}
		// Also include text content if present.
		text := extractTextContent(msg.Content)
		if text != "" {
			gc.Parts = append([]geminiPart{{Text: text}}, gc.Parts...)
		}
		return gc, nil
	}

	// Standard message: check vision content first (handles both text + images),
	// then fall back to text-only. Leave Parts empty when nothing usable remains
	// so translateRequest can drop the turn instead of emitting {}.
	parts, err := translateVisionContent(msg.Content)
	if err != nil {
		return geminiContent{}, err
	}
	if len(parts) > 0 {
		gc.Parts = parts
	} else if text := extractTextContent(msg.Content); text != "" {
		gc.Parts = []geminiPart{{Text: text}}
	}

	return gc, nil
}

// translateVisionContent converts OpenAI vision content parts to Gemini parts.
// OpenAI: [{"type":"text","text":"..."}, {"type":"image_url","image_url":{"url":"data:image/png;base64,..."}}]
// OpenAI: [{"type":"input_audio","input_audio":{"data":"<base64>","format":"wav"}}]
// OpenAI: [{"type":"file","file":{"file_id":"https://example.com/video.mp4","format":"video/mp4"}}]
// Responses: [{"type":"file","file":{"file_url":"https://example.com/invoice.pdf"}}]
// Gemini: [{text:"..."}, {inlineData:{mimeType:"image/png",data:"..."}}]
func translateVisionContent(content json.RawMessage) ([]geminiPart, error) {
	if len(content) == 0 {
		return nil, nil
	}

	var parts []struct {
		Type     string `json:"type"`
		Text     string `json:"text"`
		ImageURL *struct {
			URL    string `json:"url"`
			Detail string `json:"detail,omitempty"`
		} `json:"image_url"`
		InputAudio *struct {
			Data   string `json:"data"`
			Format string `json:"format"`
		} `json:"input_audio"`
		File *struct {
			FileID   string `json:"file_id"`
			FileData string `json:"file_data"`
			FileURL  string `json:"file_url"`
			Filename string `json:"filename"`
			Format   string `json:"format"`
		} `json:"file"`
	}
	if err := json.Unmarshal(content, &parts); err != nil {
		return nil, nil
	}

	// Only process if we find multimodal content parts (image_url, input_audio, or file).
	hasMultimodal := false
	for _, p := range parts {
		if (p.Type == "image_url" && p.ImageURL != nil) ||
			(p.Type == "input_audio" && p.InputAudio != nil) ||
			(p.Type == "file" && p.File != nil) {
			hasMultimodal = true
			break
		}
	}
	if !hasMultimodal {
		return nil, nil
	}

	var geminiParts []geminiPart
	for _, p := range parts {
		switch p.Type {
		case "text":
			if p.Text != "" {
				geminiParts = append(geminiParts, geminiPart{Text: p.Text})
			}
		case "image_url":
			if p.ImageURL == nil {
				continue
			}
			if part := parseImageURLToPart(p.ImageURL.URL); part != nil {
				geminiParts = append(geminiParts, *part)
			}
		case "input_audio":
			if p.InputAudio == nil || p.InputAudio.Data == "" {
				continue
			}
			mimeType := common.MapAudioFormatToMime(p.InputAudio.Format)
			geminiParts = append(geminiParts, geminiPart{
				InlineData: &geminiInlineData{
					MimeType: mimeType,
					Data:     p.InputAudio.Data,
				},
			})
		case "file":
			if p.File == nil {
				continue
			}
			// ``file_data`` is a data URI (``data:<mime>;base64,<b64>``) —
			// used for uploaded PDFs and documents that the caller has
			// already base64-encoded. ``file_id`` is accepted when it is
			// itself an address that Gemini can fetch (geminiFileURI).
			// ``file_url`` is the link of a Responses ``input_file``.
			//
			// An id of the caller's OpenAI account means nothing to Gemini. Beside
			// one, a file_data must be well-formed to stand for the file. With no
			// such id, one that is not is Gemini's to refuse, as before.
			uri := geminiFileURI(p.File.FileID)
			opaque := p.File.FileID != "" && uri == ""
			readData := parseImageURLToPart
			if opaque {
				readData = geminiInlineFilePart
			}
			if part := readData(p.File.FileData); part != nil {
				geminiParts = append(geminiParts, *part)
				continue
			}
			if link := models.FileLink(p.File.FileURL); link != "" {
				geminiParts = append(geminiParts, geminiPart{
					FileData: &geminiFileData{
						MimeType: models.FileLinkMediaType(p.File.Format, p.File.Filename, link),
						FileURI:  link,
					},
				})
				continue
			}
			if opaque {
				return nil, models.ErrBadRequest("unsupported_content", "gemini: a file part with an OpenAI file_id cannot be forwarded to Gemini; send file_data or file_url instead")
			}
			if uri == "" || p.File.FileData != "" { // an address beside a file_data is left out
				continue
			}
			// ``format`` carries the MIME type (e.g. "video/mp4"); fall
			// back to a permissive default so Gemini at least sees the file.
			mimeType := p.File.Format
			if mimeType == "" {
				mimeType = "application/octet-stream"
			}
			geminiParts = append(geminiParts, geminiPart{
				FileData: &geminiFileData{
					MimeType: mimeType,
					FileURI:  uri,
				},
			})
		}
	}
	return geminiParts, nil
}

// rejectOpaqueFileIDs is the refusal of a file part in content that Gemini cannot be
// sent, for a message of which only the text is sent: such a part must not go missing
// without a word.
func rejectOpaqueFileIDs(content json.RawMessage) error {
	_, err := translateVisionContent(content)
	return err
}

// geminiInlineFilePart is the part for the file_data of a file part, nil when it is none
// that Gemini can be sent: a data URI with a media type and data in base64, or a web
// address. Both are sent as they stand.
func geminiInlineFilePart(fileData string) *geminiPart {
	if strings.HasPrefix(fileData, "data:") {
		if mediaType, data := parseDataURI(fileData); !isMediaType(mediaType) || !isValidBase64Data(data) {
			return nil
		}
	} else if models.FileLink(fileData) == "" {
		return nil
	}
	return parseImageURLToPart(fileData)
}

// isMediaType reports whether s is a type and a subtype, with nothing around them.
func isMediaType(s string) bool {
	parsed, _, err := mime.ParseMediaType(s)
	return err == nil && strings.EqualFold(parsed, s) && strings.Contains(s, "/")
}

// isValidBase64Data reports whether data is padded standard base64 of at least one byte.
// Line breaks in it are allowed, as in MIME. The padding is checked here because the
// decoder reads in blocks and can miss data that follows it.
func isValidBase64Data(data string) bool {
	if digits := strings.TrimRight(data, "=\r\n"); digits == "" || strings.Contains(digits, "=") {
		return false
	}
	_, err := io.Copy(io.Discard, base64.NewDecoder(base64.StdEncoding, strings.NewReader(data)))
	return err == nil
}

// geminiFileURI is the address in the file_id of a file part, "" when it is none that
// Gemini or Vertex AI can load: a web address, or an object in Google Cloud Storage.
func geminiFileURI(id string) string {
	if isValidGCSURI(id) {
		return id
	}
	return models.FileLink(id)
}

// isValidGCSURI reports whether raw is gs://<bucket>/<object> with names that Google Cloud
// Storage allows. Space around it is refused and not cut off: at the end it could belong
// to the object's name, and the address would then name another object.
func isValidGCSURI(raw string) bool {
	const scheme = "gs://"
	if len(raw) <= len(scheme) || !strings.EqualFold(raw[:len(scheme)], scheme) || strings.TrimSpace(raw) != raw {
		return false
	}
	bucket, object, ok := strings.Cut(raw[len(scheme):], "/")
	return ok && isGCSBucketName(bucket) && isGCSObjectName(object)
}

// isGCSBucketName follows https://cloud.google.com/storage/docs/buckets#naming.
func isGCSBucketName(bucket string) bool {
	maxLen := 63
	if strings.Contains(bucket, ".") {
		maxLen = 222
	}
	if len(bucket) < 3 || len(bucket) > maxLen {
		return false
	}
	alphanumeric := func(c byte) bool { return 'a' <= c && c <= 'z' || '0' <= c && c <= '9' }
	for i := range len(bucket) {
		if c := bucket[i]; !alphanumeric(c) && c != '-' && c != '_' && c != '.' {
			return false
		}
	}
	if !alphanumeric(bucket[0]) || !alphanumeric(bucket[len(bucket)-1]) {
		return false
	}
	for label := range strings.SplitSeq(bucket, ".") {
		if label == "" || len(label) > 63 {
			return false
		}
	}
	if _, err := netip.ParseAddr(bucket); err == nil {
		return false
	}
	return !strings.HasPrefix(bucket, "goog") && !strings.Contains(bucket, "google") && !strings.Contains(bucket, "g00gle")
}

// isGCSObjectName follows https://cloud.google.com/storage/docs/objects#naming, and
// refuses every ASCII control character, not only the line breaks. The name is no path
// of a web address: %, # and ? stand for themselves.
func isGCSObjectName(object string) bool {
	if object == "" || len(object) > 1024 || !utf8.ValidString(object) {
		return false
	}
	if object == "." || object == ".." || strings.HasPrefix(object, ".well-known/acme-challenge/") {
		return false
	}
	return !strings.ContainsFunc(object, func(r rune) bool { return r < 0x20 || r == 0x7f })
}

// parseImageURLToPart converts an image URL to the appropriate Gemini part.
// Data URIs (data:image/png;base64,...) → inlineData.
// HTTP/HTTPS URLs → fileData (Gemini supports fileUri for remote images).
func parseImageURLToPart(imageURL string) *geminiPart {
	if strings.HasPrefix(imageURL, "data:") {
		mediaType, data := parseDataURI(imageURL)
		if data == "" {
			return nil
		}
		return &geminiPart{
			InlineData: &geminiInlineData{
				MimeType: mediaType,
				Data:     data,
			},
		}
	}
	if strings.HasPrefix(imageURL, "http://") || strings.HasPrefix(imageURL, "https://") {
		// Infer MIME type from URL extension; default to a generic type.
		mimeType := inferImageMimeType(imageURL)
		return &geminiPart{
			FileData: &geminiFileData{
				MimeType: mimeType,
				FileURI:  imageURL,
			},
		}
	}
	return nil
}

// inferImageMimeType guesses a MIME type from the URL path extension.
func inferImageMimeType(url string) string {
	lower := strings.ToLower(url)
	// Strip query/fragment before checking extension.
	if idx := strings.IndexAny(lower, "?#"); idx != -1 {
		lower = lower[:idx]
	}
	switch {
	case strings.HasSuffix(lower, ".png"):
		return "image/png"
	case strings.HasSuffix(lower, ".jpg"), strings.HasSuffix(lower, ".jpeg"):
		return "image/jpeg"
	case strings.HasSuffix(lower, ".gif"):
		return "image/gif"
	case strings.HasSuffix(lower, ".webp"):
		return "image/webp"
	case strings.HasSuffix(lower, ".svg"):
		return "image/svg+xml"
	default:
		return "image/jpeg" // safe default for most image URLs
	}
}

// parseDataURI extracts media type and base64 data from a data URI.
func parseDataURI(uri string) (mediaType, data string) {
	after := strings.TrimPrefix(uri, "data:")
	semicolonIdx := strings.Index(after, ";")
	if semicolonIdx < 0 {
		return "", ""
	}
	mediaType = after[:semicolonIdx]
	rest := after[semicolonIdx+1:]
	if strings.HasPrefix(rest, "base64,") {
		data = strings.TrimPrefix(rest, "base64,")
	}
	return mediaType, data
}

func translateResponse(resp *geminiResponse, model string) *models.ChatCompletionResponse {
	result := &models.ChatCompletionResponse{
		ID:      fmt.Sprintf("gen-%d", time.Now().UnixNano()),
		Object:  "chat.completion",
		Created: time.Now().Unix(),
		Model:   model,
	}

	if resp.UsageMetadata != nil {
		// A non-streamed response is complete: it closes generation.
		result.Usage = resp.UsageMetadata.toUsage(true)
	}
	if stu := groundingUsage(resp.Candidates); stu != nil {
		if result.Usage == nil {
			result.Usage = &models.Usage{}
		}
		result.Usage.ServerToolUse = stu
	}

	attachMedia(&result.Usage, resp, false)

	if len(resp.Candidates) > 0 {
		candidate := resp.Candidates[0]
		msg := models.Message{Role: "assistant"}

		var textParts []string
		var reasoningParts []string
		var imageParts []geminiInlineData
		var audioParts []geminiInlineData
		var toolCalls []models.ToolCall
		var pendingThoughtSig string

		for _, part := range candidate.Content.Parts {
			// Retain a signature emitted on a preceding non-call part (such as
			// a thought summary part) so a following functionCall that omits
			// its own signature still carries it across turns.
			if part.FunctionCall == nil && strings.TrimSpace(part.ThoughtSignature) != "" {
				pendingThoughtSig = part.ThoughtSignature
			}
			// Thought summaries (returned when includeThoughts is set) surface
			// as reasoning_content — kept out of user-visible content but no
			// longer discarded. Signatures still ride on the functionCall part.
			if part.Thought && part.FunctionCall == nil {
				if part.Text != "" {
					reasoningParts = append(reasoningParts, part.Text)
				}
				continue
			}
			if part.Text != "" {
				textParts = append(textParts, part.Text)
			}
			if part.InlineData != nil {
				if isAudioMimeType(part.InlineData.MimeType) {
					audioParts = append(audioParts, *part.InlineData)
				} else {
					imageParts = append(imageParts, *part.InlineData)
				}
			}
			if part.FunctionCall != nil {
				sig := part.ThoughtSignature
				if strings.TrimSpace(sig) == "" {
					sig = pendingThoughtSig
				}
				pendingThoughtSig = ""
				// Random, not the part index: clients keep ids across rounds,
				// so a per-response "call_1" repeats in the conversation.
				// Smuggle thoughtSignature through the id so it survives the
				// OpenAI and Anthropic client round-trips and we can restore it
				// on the next request: Gemini rejects subsequent turns otherwise.
				toolCallID := packToolCallID(models.NewToolCallID(), sig)
				toolCalls = append(toolCalls, models.ToolCall{
					ID:   toolCallID,
					Type: "function",
					Function: models.FunctionCall{
						Name:      part.FunctionCall.Name,
						Arguments: part.FunctionCall.arguments(),
					},
				})
			}
		}

		if len(audioParts) > 0 {
			// Response contains audio — use OpenAI multipart content format with audio parts:
			// [{"type":"text","text":"..."},{"type":"audio","audio":{"data":"<base64>","format":"pcm16"}}]
			var contentParts []map[string]interface{}
			if len(textParts) > 0 {
				combined := strings.Join(textParts, "")
				contentParts = append(contentParts, map[string]interface{}{
					"type": "text",
					"text": combined,
				})
			}
			for _, aud := range audioParts {
				contentParts = append(contentParts, map[string]interface{}{
					"type": "audio",
					"audio": map[string]string{
						"data":   aud.Data,
						"format": audioMimeToFormat(aud.MimeType),
					},
				})
			}
			msg.Content = json.RawMessage(mustMarshal(contentParts))
		} else if len(imageParts) > 0 {
			// Response contains images — use OpenAI multipart content format:
			// [{"type":"text","text":"..."},{"type":"image_url","image_url":{"url":"data:mime;base64,..."}}]
			var contentParts []map[string]interface{}
			if len(textParts) > 0 {
				combined := strings.Join(textParts, "")
				contentParts = append(contentParts, map[string]interface{}{
					"type": "text",
					"text": combined,
				})
			}
			for _, img := range imageParts {
				dataURI := fmt.Sprintf("data:%s;base64,%s", img.MimeType, img.Data)
				contentParts = append(contentParts, map[string]interface{}{
					"type": "image_url",
					"image_url": map[string]string{
						"url": dataURI,
					},
				})
			}
			msg.Content = json.RawMessage(mustMarshal(contentParts))
		} else if len(textParts) > 0 {
			// Text-only response — keep the simple string format for backward compat.
			combined := strings.Join(textParts, "")
			msg.Content = json.RawMessage(mustMarshal(combined))
		}
		if len(toolCalls) > 0 {
			msg.ToolCalls = toolCalls
		}
		if len(reasoningParts) > 0 {
			msg.ReasoningContent = strings.Join(reasoningParts, "")
		}
		// Sources for a grounded answer, measured against the text the model
		// produced rather than any multipart wrapper around it, beside the
		// groundingMetadata as sent.
		msg.Annotations = groundingAnnotations(candidate.GroundingMetadata, len(strings.Join(textParts, "")))

		rawFinishReason := candidate.FinishReason
		mappedFinishReason := mapGeminiFinishReasonWithToolCalls(rawFinishReason, len(toolCalls) > 0)
		emptyCandidate := !hasAnyUsablePart(candidate.Content.Parts) && hasZeroOutputTokens(result.Usage)
		logCandidateFinish(model, rawFinishReason, mappedFinishReason, emptyCandidate, false)

		result.Choices = []models.Choice{
			{
				Index:              0,
				Message:            msg,
				FinishReason:       mappedFinishReason,
				NativeFinishReason: rawFinishReason,
			},
		}
	} else if resp.promptBlocked() {
		rawFinishReason := resp.PromptFeedback.BlockReason
		logPromptBlocked(model, rawFinishReason, false)
		// A blocked prompt is a finished, empty answer, as SAFETY on a
		// candidate is, rather than a response with no choice to read.
		result.Choices = []models.Choice{{
			Index:              0,
			Message:            models.Message{Role: "assistant"},
			FinishReason:       promptBlockedFinish,
			NativeFinishReason: rawFinishReason,
		}}
	}

	return result
}

// groundingAnnotationType is the annotation that carries a candidate's
// groundingMetadata on the translated message.
const groundingAnnotationType = "grounding_metadata"

// groundingAnnotations is a grounded candidate's annotations: one OpenAI
// url_citation per web source (groundingCitations), which is the shape an
// OpenAI client already reads, and then the candidate's groundingMetadata
// itself, unmodified, as one annotation ({"type": "grounding_metadata",
// "grounding_metadata": {...}}). The Gemini API terms require the Search
// Suggestion (searchEntryPoint) to be shown with the Grounded Results and
// forbid modifying them, so the metadata is passed through as sent, and the
// gateway never touches the text. nil when the candidate was not grounded.
func groundingAnnotations(metadata json.RawMessage, textLen int) json.RawMessage {
	if len(metadata) == 0 || string(metadata) == "null" {
		return nil
	}
	type groundingAnnotation struct {
		Type              string          `json:"type"`
		GroundingMetadata json.RawMessage `json:"grounding_metadata"`
	}
	citations := groundingCitations(metadata, textLen)
	list := make([]any, 0, len(citations)+1)
	for _, c := range citations {
		list = append(list, c)
	}
	list = append(list, groundingAnnotation{Type: groundingAnnotationType, GroundingMetadata: metadata})
	b, err := json.Marshal(list)
	if err != nil {
		slog.Warn("gemini: could not encode grounding annotations, dropping them", "error", err)
		return nil
	}
	return b
}

// geminiGrounding is the part of a candidate's groundingMetadata that is
// billed: the search queries it ran and the kind of each source.
type geminiGrounding struct {
	WebSearchQueries []string `json:"webSearchQueries"`
	GroundingChunks  []struct {
		Web  json.RawMessage `json:"web"`
		Maps json.RawMessage `json:"maps"`
	} `json:"groundingChunks"`
}

// groundingUsage counts the response's grounding into server-tool usage
// (plan V2): the search queries, summed over the candidates (Gemini 3 and
// later bill each), and whether the prompt was grounded with Google Search
// or Google Maps, that is whether a candidate cites a source of that kind
// (Gemini 2.5 bills each grounded prompt; with dynamic retrieval a
// response without a source is not charged). nil when nothing was grounded.
func groundingUsage(candidates []geminiCandidate) *models.ServerToolUsage {
	var u models.ServerToolUsage
	for i := range candidates {
		raw := candidates[i].GroundingMetadata
		if len(raw) == 0 {
			continue
		}
		var g geminiGrounding
		if err := json.Unmarshal(raw, &g); err != nil {
			continue
		}
		u.WebSearchQueries += len(g.WebSearchQueries)
		for _, c := range g.GroundingChunks {
			if len(c.Web) > 0 && string(c.Web) != "null" {
				u.GroundedPrompts = 1
			}
			if len(c.Maps) > 0 && string(c.Maps) != "null" {
				u.MapsGroundedPrompts = 1
			}
		}
	}
	if u.WebSearchQueries+u.GroundedPrompts+u.MapsGroundedPrompts == 0 {
		return nil
	}
	return &u
}

// setTokenDetails records Gemini's cached-content and thinking tokens in u's
// detail sidecars (cached and reasoning tokens) and writes them through to the
// raw details, keeping every subfield already there. promptTokenCount already
// counts the cached content, and the completion count includes the thoughts.
// A reported cached count goes out even when it is 0, as it always has.
func setTokenDetails(u *models.Usage, cached *int, thoughts int) {
	if cached != nil {
		if u.PromptTokensDetails == nil {
			details, _ := json.Marshal(map[string]int{"cached_tokens": *cached})
			raw := json.RawMessage(details)
			u.PromptTokensDetails = &raw
		}
		u.PromptDetails.CachedTokens = *cached
	}
	u.CompletionDetails.ReasoningTokens = thoughts
	u.MergeDetails()
}

func mapRoleToGemini(role string) string {
	switch role {
	case "assistant":
		return "model"
	case "user", "developer":
		return "user"
	default:
		return role
	}
}

const (
	finishReasonStop          = "stop"
	finishReasonLength        = "length"
	finishReasonToolCalls     = "tool_calls"
	finishReasonContentFilter = "content_filter"
	emptyContentsFallbackText = "."

	geminiFinishReasonStop                   = "STOP"
	geminiFinishReasonMaxTokens              = "MAX_TOKENS"
	geminiFinishReasonSafety                 = "SAFETY"
	geminiFinishReasonRecitation             = "RECITATION"
	geminiFinishReasonBlocklist              = "BLOCKLIST"
	geminiFinishReasonProhibitedContent      = "PROHIBITED_CONTENT"
	geminiFinishReasonSPII                   = "SPII"
	geminiFinishReasonImageSafety            = "IMAGE_SAFETY"
	geminiFinishReasonImageProhibitedContent = "IMAGE_PROHIBITED_CONTENT"
	geminiFinishReasonImageRecitation        = "IMAGE_RECITATION"

	// Vertex and the Gemini API name different ones of these.
	geminiFinishReasonLanguage         = "LANGUAGE"
	geminiFinishReasonModelArmor       = "MODEL_ARMOR"
	geminiFinishReasonEscalation       = "ESCALATION"
	geminiFinishReasonAccountLimited   = "PUP_LIMITED_DISABLED"
	geminiFinishReasonMalformedCall    = "MALFORMED_FUNCTION_CALL"
	geminiFinishReasonUnexpectedCall   = "UNEXPECTED_TOOL_CALL"
	geminiFinishReasonTooManyCalls     = "TOO_MANY_TOOL_CALLS"
	geminiFinishReasonMalformedAnswer  = "MALFORMED_RESPONSE"
	geminiFinishReasonContinuation     = "CONTINUATION"
	geminiFinishReasonMissingSignature = "MISSING_THOUGHT_SIGNATURE"
	geminiFinishReasonNoImage          = "NO_IMAGE"
	geminiFinishReasonImageOther       = "IMAGE_OTHER"
	geminiFinishReasonOther            = "OTHER"
)

func mapGeminiFinishReason(reason string) string {
	switch reason {
	case geminiFinishReasonMaxTokens:
		return finishReasonLength
	case geminiFinishReasonMalformedCall,
		geminiFinishReasonUnexpectedCall,
		geminiFinishReasonTooManyCalls,
		geminiFinishReasonMalformedAnswer,
		geminiFinishReasonContinuation,
		geminiFinishReasonMissingSignature,
		geminiFinishReasonNoImage,
		geminiFinishReasonImageOther,
		geminiFinishReasonOther:
		// The answer is not whole, and OpenAI has no finish reason that says why.
		// native_finish_reason does.
		return finishReasonLength
	case geminiFinishReasonSafety,
		geminiFinishReasonRecitation,
		geminiFinishReasonBlocklist,
		geminiFinishReasonProhibitedContent,
		geminiFinishReasonSPII,
		geminiFinishReasonImageSafety,
		geminiFinishReasonImageProhibitedContent,
		geminiFinishReasonImageRecitation,
		geminiFinishReasonLanguage,
		geminiFinishReasonModelArmor,
		geminiFinishReasonEscalation,
		geminiFinishReasonAccountLimited:
		return finishReasonContentFilter
	default:
		// Keep provider-specific reasons in native_finish_reason for strict OpenAI clients.
		return finishReasonStop
	}
}

func mapGeminiFinishReasonWithToolCalls(reason string, hasToolCalls bool) string {
	mapped := mapGeminiFinishReason(reason)
	// An answer that is not whole can lack a further call.
	if hasToolCalls && mapped != finishReasonLength {
		return finishReasonToolCalls
	}
	return mapped
}

func hasZeroOutputTokens(usage *models.Usage) bool {
	return usage == nil || usage.CompletionTokens == 0
}

func logCandidateFinish(model, rawReason, mappedReason string, emptyCandidate, stream bool) {
	level, message := slog.LevelInfo, "gemini: candidate finished with non-stop reason"
	switch {
	case emptyCandidate:
		level, message = slog.LevelWarn, "gemini: candidate returned empty content"
	case mappedReason == finishReasonStop && rawReason != geminiFinishReasonStop,
		mappedReason == finishReasonLength && rawReason != geminiFinishReasonMaxTokens:
		level, message = slog.LevelWarn, "gemini: candidate finished with unmapped or error reason"
	case rawReason == geminiFinishReasonStop || rawReason == "":
		level, message = slog.LevelDebug, "gemini: candidate finished"
	}
	slog.Log(context.Background(), level, message,
		"model", model,
		"finish_reason", mappedReason,
		"native_finish_reason", rawReason,
		"stream", stream,
	)
}

func logPromptBlocked(model, blockReason string, stream bool) {
	slog.Warn("gemini: prompt blocked with no candidates",
		"model", model,
		"finish_reason", promptBlockedFinish,
		"native_finish_reason", blockReason,
		"stream", stream,
	)
}

func parseGeminiError(status int, body []byte, secrets ...string) *models.APIError {
	var errResp geminiErrorResponse
	parsed, inArray := false, false
	trimmed := bytes.TrimSpace(body)
	if len(trimmed) > 0 && trimmed[0] == '[' {
		var arr []geminiErrorResponse
		if err := json.Unmarshal(trimmed, &arr); err == nil && len(arr) > 0 && arr[0].Error.Message != "" {
			errResp = arr[0]
			parsed, inArray = true, true
		}
	} else if err := json.Unmarshal(trimmed, &errResp); err == nil && errResp.Error.Message != "" {
		parsed = true
	}
	if parsed {
		// An answer with no RPC status is coded by its HTTP status:
		// "provider_" alone names nothing.
		code := "provider_" + common.RedactProviderText(errResp.Error.Status, secrets...)
		if errResp.Error.Status == "" {
			code = fmt.Sprintf("provider_%d", status)
		}
		return &models.APIError{
			Status:         mapGeminiStatus(errResp.Error.Status),
			Type:           mapGeminiErrorType(errResp.Error.Status),
			Code:           code,
			Message:        common.RedactProviderText(errResp.Error.Message, secrets...),
			ProviderStatus: status,
			FailoverAs502:  inArray,
		}
	}

	// Redact before the cut: a cut inside a URL or token can leave part of a
	// credential that no longer reads as one.
	msg := common.ErrorExcerpt(body, common.DefaultErrorExcerptLength, secrets...)
	e := models.ErrUpstreamProvider(status, fmt.Sprintf("gemini error (HTTP %d): %s", status, msg))
	e.ProviderStatus = status // A real HTTP refusal, not a synthetic gateway failure.
	return e
}

func mapGeminiStatus(status string) int {
	switch status {
	case "INVALID_ARGUMENT":
		return http.StatusBadRequest
	case "UNAUTHENTICATED":
		return http.StatusUnauthorized
	case "PERMISSION_DENIED":
		return http.StatusForbidden
	case "NOT_FOUND":
		return http.StatusNotFound
	case "RESOURCE_EXHAUSTED":
		return http.StatusTooManyRequests
	default:
		return http.StatusBadGateway
	}
}

func mapGeminiErrorType(status string) string {
	switch status {
	case "INVALID_ARGUMENT":
		return models.ErrTypeInvalidRequest
	case "UNAUTHENTICATED":
		return models.ErrTypeAuthentication
	case "PERMISSION_DENIED":
		return models.ErrTypePermission
	case "NOT_FOUND":
		return models.ErrTypeNotFound
	case "RESOURCE_EXHAUSTED":
		return models.ErrTypeRateLimit
	default:
		return models.ErrTypeUpstream
	}
}

func buildURL(baseURL, model string, stream bool) string {
	if isVertexAI(baseURL) {
		return buildVertexURL(baseURL, model, stream)
	}
	if stream {
		return fmt.Sprintf("%s/v1beta/models/%s:streamGenerateContent?alt=sse", baseURL, model)
	}
	return fmt.Sprintf("%s/v1beta/models/%s:generateContent", baseURL, model)
}

// isVertexAI detects Vertex AI base URLs: the global and regional
// *aiplatform.googleapis.com hosts, and the eu/us multi-region
// aiplatform.{eu|us}.rep.googleapis.com hosts.
func isVertexAI(baseURL string) bool {
	return strings.Contains(baseURL, "aiplatform.googleapis.com") || vertexMultiRegionURL(baseURL)
}

// buildVertexURL constructs the Vertex AI URL format.
// Expects baseURL like: https://us-central1-aiplatform.googleapis.com
// with project/location embedded in the URL path already, or via headers.
func buildVertexURL(baseURL, model string, stream bool) string {
	action := "generateContent"
	if stream {
		action = "streamGenerateContent?alt=sse"
	}
	// If the baseURL already contains a full path with project/location, use it directly.
	// Otherwise, use the v1beta1 models endpoint.
	if strings.Contains(baseURL, "/projects/") {
		return fmt.Sprintf("%s/publishers/google/models/%s:%s", baseURL, model, action)
	}
	return fmt.Sprintf("%s/v1beta1/models/%s:%s", baseURL, model, action)
}

// translateToolChoice maps OpenAI tool_choice to Gemini functionCallingConfig.
// OpenAI: "none" / "auto" / "required" / {"type":"function","function":{"name":"X"}}
// Gemini: mode "NONE" / "AUTO" / "ANY", with optional allowedFunctionNames.
var errUnsupportedToolChoice = errors.New("unsupported tool_choice")

func translateToolChoice(raw json.RawMessage) *geminiFunctionCallingConfig {
	tc, _ := parseToolChoice(raw)
	return tc
}

func parseToolChoice(raw json.RawMessage) (*geminiFunctionCallingConfig, error) {
	if len(raw) == 0 || string(raw) == "null" {
		return nil, nil
	}
	var s string
	if err := json.Unmarshal(raw, &s); err == nil {
		switch s {
		case "none":
			return &geminiFunctionCallingConfig{Mode: "NONE"}, nil
		case "auto":
			return &geminiFunctionCallingConfig{Mode: "AUTO"}, nil
		case "required":
			return &geminiFunctionCallingConfig{Mode: "ANY"}, nil
		}
		return nil, errUnsupportedToolChoice
	}

	var obj struct {
		Type                   string                `json:"type"`
		Name                   string                `json:"name"`
		DisableParallelToolUse models.ToolChoiceBool `json:"disable_parallel_tool_use"`
		Function               struct {
			Name string `json:"name"`
		} `json:"function"`
	}
	if err := json.Unmarshal(raw, &obj); err != nil {
		return nil, errUnsupportedToolChoice
	}
	if obj.Name != "" && obj.Function.Name != "" && obj.Name != obj.Function.Name {
		return nil, errUnsupportedToolChoice
	}
	named := func(name string) (*geminiFunctionCallingConfig, error) {
		return &geminiFunctionCallingConfig{Mode: "ANY", AllowedFunctionNames: []string{name}}, nil
	}
	switch obj.Type {
	case "function":
		if obj.Function.Name != "" {
			return named(obj.Function.Name)
		}
		if obj.Name != "" {
			return named(obj.Name)
		}
	case "tool":
		if obj.Name != "" {
			return named(obj.Name)
		}
	case "auto":
		return &geminiFunctionCallingConfig{Mode: "AUTO"}, nil
	case "none":
		return &geminiFunctionCallingConfig{Mode: "NONE"}, nil
	case "any":
		return &geminiFunctionCallingConfig{Mode: "ANY"}, nil
	case "allowed_tools":
		return nil, nil
	}
	return nil, errUnsupportedToolChoice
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

// hasAudioModality checks if "audio" is present in the modalities list.
func hasAudioModality(modalities []string) bool {
	for _, m := range modalities {
		if strings.EqualFold(m, "audio") {
			return true
		}
	}
	return false
}

// mapVoiceToGemini maps OpenAI voice names to Gemini prebuilt voice names.
// If the voice is not a recognized OpenAI name, it's passed through as-is
// (allowing direct use of Gemini voice names like "Kore", "Puck", etc.).
func mapVoiceToGemini(voice string) string {
	switch strings.ToLower(voice) {
	case "alloy":
		return "Kore"
	case "echo":
		return "Charon"
	case "fable":
		return "Puck"
	case "onyx":
		return "Fenrir"
	case "nova":
		return "Aoede"
	case "shimmer":
		return "Leda"
	default:
		// Pass through — allows using Gemini-native voice names directly.
		return voice
	}
}

// isAudioMimeType returns true if the MIME type represents audio content.
func isAudioMimeType(mimeType string) bool {
	return strings.HasPrefix(strings.ToLower(mimeType), "audio/")
}

// audioMimeToFormat converts a Gemini audio MIME type to the OpenAI audio format string.
// Gemini TTS returns audio/L16 (PCM16) at 24000 Hz.
func audioMimeToFormat(mimeType string) string {
	lower := strings.ToLower(mimeType)
	switch {
	case strings.Contains(lower, "l16"), strings.Contains(lower, "pcm"):
		return "pcm16"
	case strings.Contains(lower, "mp3"), strings.Contains(lower, "mpeg"):
		return "mp3"
	case strings.Contains(lower, "opus"):
		return "opus"
	case strings.Contains(lower, "wav"):
		return "wav"
	case strings.Contains(lower, "flac"):
		return "flac"
	default:
		return "pcm16" // Gemini default
	}
}
