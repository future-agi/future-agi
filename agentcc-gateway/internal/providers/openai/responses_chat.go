package openai

import (
	"bufio"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"slices"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// Chat requests carried over OpenAI's Responses API.
//
// Some OpenAI models take function tools on chat completions only with
// reasoning off, and some never (toolRoutes): gpt-5.6 answers 400 "Function tools
// with reasoning_effort are not supported ... use /v1/responses or set
// reasoning_effort to 'none'".
// The provider's own ChatCompletion and StreamChatCompletion send such a request
// to /v1/responses instead and translate the answer back, so the model keeps
// its tools and its reasoning. Deciding there, rather than in each caller,
// covers every path that sends a chat request upstream: /v1/chat/completions
// (with failover, model fallbacks and async jobs), /v1/messages and the GenAI
// routes that translate into a chat request, scheduled completions, batches and
// the traffic mirror.

// ChatNeedsResponses reports whether req must go to the Responses API: the
// official API is the only upstream that serves both endpoints, and req is one
// that NeedsResponses refuses on chat completions.
func (p *Provider) ChatNeedsResponses(req *models.ChatCompletionRequest) bool {
	return p.openAIAPI && NeedsResponses(req)
}

// NeedsResponses reports whether chat completions refuse req, whatever the
// host, by OpenAI's rule for its model (ToolRoute.Refuses): for its tools, or
// because they do not serve the model. Where the model takes
// tools with reasoning_effort "none", a caller who sends that stays on chat
// completions as asked.
func NeedsResponses(req *models.ChatCompletionRequest) bool {
	return req != nil && toolRouteOf(resolveModelName(req.Model)).Refuses(req)
}

// HasOwnTool reports whether req has a tool of the caller, a function or a custom
// tool: the kinds that the Responses route carries.
func HasOwnTool(req *models.ChatCompletionRequest) bool {
	return req != nil && slices.ContainsFunc(req.Tools, func(t models.Tool) bool {
		_, custom := t.Custom()
		return custom || isFunctionTool(t)
	})
}

// isFunctionTool reports whether t is a plain function tool. Any other entry
// keeps the caller's bytes in Raw (see models.Tool).
func isFunctionTool(t models.Tool) bool {
	return len(t.Raw) == 0 && (t.Type == "" || t.Type == "function")
}

// effortNone is the reasoning effort of a caller who turned reasoning off.
const effortNone = "none"

// reasoningEffort is the caller's reasoning_effort, "" when it is not sent or not a
// string.
func reasoningEffort(req *models.ChatCompletionRequest) string {
	var effort string
	_ = json.Unmarshal(req.Extra["reasoning_effort"], &effort)
	return effort
}

// ChatCompletionViaResponses serves a chat request on the Responses API.
func (p *Provider) ChatCompletionViaResponses(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	return p.overResponses().Chat(ctx, req)
}

// StreamChatCompletionViaResponses streams a chat request on the Responses
// API, as chat completion chunks. The channels close as StreamChatCompletion's
// do: errs first, then chunks.
func (p *Provider) StreamChatCompletionViaResponses(ctx context.Context, req *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	chunks := make(chan models.StreamChunk, 64)
	errs := make(chan error, 1)
	go func() {
		defer close(chunks)
		defer close(errs)
		if err := p.overResponses().Stream(ctx, req, chunks); err != nil {
			errs <- err
		}
	}()
	return chunks, errs
}

func (p *Provider) overResponses() OverResponses {
	return OverResponses{
		ProviderID: p.id, Policy: "openai", Model: resolveModelName, Route: toolRouteOf,
		Create: p.CreateResponse, CreateStream: p.StreamResponse,
		Secrets: func(ctx context.Context) []string { return []string{p.apiKey, p.credential(ctx)} },
	}
}

// OverResponses carries chat requests over a Responses API, OpenAI's own or that of
// a host with the same one.
type OverResponses struct {
	ProviderID string
	Policy     string                 // the provider's name in a refusal of its tool policy
	Model      func(string) string    // the name the host knows a request's model by
	Route      func(string) ToolRoute // the host's rule for that name
	// Create and CreateStream send the body of a Responses request.
	Create       func(ctx context.Context, body []byte) ([]byte, int, error)
	CreateStream func(ctx context.Context, body []byte) (io.ReadCloser, int, error)
	// Secrets are the credentials a request is sent with, kept out of error texts.
	Secrets func(ctx context.Context) []string
}

// body translates req, which its tool policy has let through.
func (o OverResponses) body(req *models.ChatCompletionRequest, stream bool) ([]byte, error) {
	prepared, policyErr := common.PrepareDirectToolPolicy(req, common.ToolPolicySupport{Provider: o.Policy, ParallelCalls: true, RequiredChoice: true, NamedChoice: true, NoneChoice: true, StructuredAllowedTools: true})
	if policyErr != nil {
		return nil, policyErr
	}
	rr, apiErr := responsesRequestFor(prepared, stream, o.Model(prepared.Model), o.Route)
	if apiErr != nil {
		return nil, apiErr
	}
	body, err := json.Marshal(rr)
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("marshaling responses request: %v", err))
	}
	logResponsesDrops(prepared)
	return body, nil
}

// Chat serves one chat request.
func (o OverResponses) Chat(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	body, err := o.body(req, false)
	if err != nil {
		return nil, err
	}
	respBody, _, err := o.Create(ctx, body)
	if err != nil {
		return nil, err
	}
	var resp responsesResponse
	if err := answer.Unmarshal(ctx, respBody, &resp); err != nil {
		return nil, models.ErrUpstreamProvider(http.StatusBadGateway, fmt.Sprintf("parsing responses response: %v", err))
	}
	// A failed response can come back as a 200; fail it as the stream's
	// response.failed does, rather than answer an empty completion.
	if resp.Status == "failed" {
		msg := "response failed"
		if resp.Error != nil && resp.Error.Message != "" {
			msg = common.RedactProviderText(resp.Error.Message, o.Secrets(ctx)...)
		}
		return nil, models.ErrUpstreamProvider(http.StatusBadGateway, msg)
	}
	return resp.toChat()
}

// Stream streams one chat request to chunks. An error before the first chunk is the
// host's answer to the request itself.
func (o OverResponses) Stream(ctx context.Context, req *models.ChatCompletionRequest, chunks chan<- models.StreamChunk) error {
	body, err := o.body(req, true)
	if err != nil {
		return err
	}
	callCtx, stop := context.WithCancel(ctx)
	defer stop()
	stream, _, err := o.CreateStream(callCtx, body)
	if err != nil {
		return err
	}
	defer stream.Close()

	conv := responsesStreamConverter{model: req.Model, created: time.Now().Unix(), secrets: o.Secrets(ctx)}
	send := func(chunk models.StreamChunk) bool {
		chunk.ReceivedAt = time.Now()
		select {
		case chunks <- chunk:
			return true
		case <-ctx.Done():
			return false
		}
	}

	// response.completed carries the whole response, so an event can be as
	// large as the output.
	scanner := bufio.NewScanner(stream)
	scanner.Buffer(make([]byte, 0, common.StreamBuffer), 32<<20)
	waiting := false // for the usage, after an item that chat cannot carry
	for scanner.Scan() {
		data, ok := strings.CutPrefix(scanner.Text(), "data: ")
		if !ok {
			continue
		}
		if err := answer.Check(data); err != nil {
			return common.ReadError(err, 0, "responses stream read")
		}
		var ev responsesStreamEvent
		if err := answer.UnmarshalEvent(ctx, data, &ev); err != nil {
			slog.Warn("failed to parse responses stream event", models.ErrorTypeAttr(err), "provider", o.ProviderID)
			continue
		}
		if common.ResponsesModelBegun(ev.Type) {
			models.StreamStarted(ctx)
		}
		out, apiErr := conv.convert(&ev)
		if apiErr != nil {
			return apiErr
		}
		for _, chunk := range out {
			if !send(chunk) {
				return nil
			}
			conv.answered = conv.answered || chunk.CarriesAnswer()
		}
		if conv.done {
			return nil
		}
		answer.Taken(ctx, chunks, len(data))
		if conv.refused != nil && !waiting {
			waiting = true
			defer time.AfterFunc(refusedUsageWait, stop).Stop()
		}
	}
	if ctx.Err() != nil {
		return nil
	}
	if conv.refused != nil {
		return conv.refused
	}
	if err := scanner.Err(); err != nil {
		return common.ReadError(err, 0, "responses stream read")
	}
	// Without its terminal event the answer may be cut short.
	return models.ErrUpstreamProvider(http.StatusBadGateway, "responses stream ended before the response completed")
}

// Drops names the settings that a request which goes over the Responses API leaves
// behind, for a request that it can carry.
func (o OverResponses) Drops(req *models.ChatCompletionRequest) []string {
	drops := models.ResponsesOmittedParams(req)
	if len(drops) == 0 {
		return nil
	}
	out, apiErr := responsesRequestFor(req, req.Stream, o.Model(req.Model), o.Route)
	if apiErr != nil {
		return nil
	}
	if _, err := json.Marshal(out); err != nil {
		return nil
	}
	return drops
}

// carriedExtras are the chat fields without one of their own in the request type that
// responsesRequestFor carries, and stream_options, which every stream has here.
var carriedExtras = map[string]bool{
	"reasoning_effort": true, "parallel_tool_calls": true, "store": true, "verbosity": true, "metadata": true, "moderation": true,
	"safety_identifier": true, "prompt_cache_key": true, "prompt_cache_retention": true, "prompt_cache_options": true, "stream_options": true,
}

// minOutputTokens is the lowest output limit that the Responses API takes.
const minOutputTokens = 16

// TakesAll reports whether the Responses API takes req as it is: no setting of it is left
// out, and nothing is refused.
func (o OverResponses) TakesAll(req *models.ChatCompletionRequest) bool {
	if len(models.ResponsesOmittedParams(req)) > 0 || len(req.Modalities) > 0 || req.Audio != nil {
		return false
	}
	for name := range req.Extra {
		if !carriedExtras[name] {
			return false
		}
	}
	out, apiErr := responsesRequestFor(req, req.Stream, o.Model(req.Model), o.Route)
	return apiErr == nil && (out.MaxOutputTokens == nil || *out.MaxOutputTokens >= minOutputTokens)
}

// ── request ────────────────────────────────────────────────────────────────

type responsesRequest struct {
	Model             string              `json:"model"`
	Input             []any               `json:"input"`
	Tools             []json.RawMessage   `json:"tools,omitempty"`
	ToolChoice        json.RawMessage     `json:"tool_choice,omitempty"`
	ParallelToolCalls *bool               `json:"parallel_tool_calls,omitempty"`
	MaxOutputTokens   *int                `json:"max_output_tokens,omitempty"`
	Temperature       *float64            `json:"temperature,omitempty"`
	TopP              *float64            `json:"top_p,omitempty"`
	Reasoning         *responsesReasoning `json:"reasoning,omitempty"`
	Text              *responsesText      `json:"text,omitempty"`
	User              string              `json:"user,omitempty"`
	ServiceTier       string              `json:"service_tier,omitempty"`
	// Carried from chat fields of the same name.
	PromptCacheKey       json.RawMessage `json:"prompt_cache_key,omitempty"`
	PromptCacheRetention json.RawMessage `json:"prompt_cache_retention,omitempty"`
	PromptCacheOptions   json.RawMessage `json:"prompt_cache_options,omitempty"`
	Moderation           json.RawMessage `json:"moderation,omitempty"`
	SafetyIdentifier     json.RawMessage `json:"safety_identifier,omitempty"`
	Metadata             json.RawMessage `json:"metadata,omitempty"`
	// Store is the caller's store, false when not set: chat completions store
	// nothing by default, and the Responses API stores unless told not to.
	Store  bool `json:"store"`
	Stream bool `json:"stream,omitempty"`
}

type responsesReasoning struct {
	Effort string `json:"effort"`
}

// responsesText carries the output format, chat's response_format, and chat's
// verbosity.
type responsesText struct {
	Format    json.RawMessage `json:"format,omitempty"`
	Verbosity json.RawMessage `json:"verbosity,omitempty"`
}

// responsesJSONSchemaFormat is a json_schema text format. The Responses API
// takes chat's json_schema fields one level up.
type responsesJSONSchemaFormat struct {
	Type        string          `json:"type"`
	Name        string          `json:"name"`
	Description string          `json:"description,omitempty"`
	Schema      json.RawMessage `json:"schema,omitempty"`
	// Strict is always sent, as on function tools: chat completions default it
	// to false, and the Responses API makes json_schema strict by default.
	Strict bool `json:"strict"`
}

type responsesMessage struct {
	Type    string             `json:"type"`
	Role    string             `json:"role"`
	Content []responsesContent `json:"content"`
}

type responsesContent struct {
	Type     string `json:"type"`
	Text     string `json:"text,omitempty"`
	ImageURL string `json:"image_url,omitempty"`
	Detail   string `json:"detail,omitempty"`
	FileData string `json:"file_data,omitempty"`
	FileID   string `json:"file_id,omitempty"`
	Filename string `json:"filename,omitempty"`
	Refusal  string `json:"refusal,omitempty"`
	// CacheBreakpoint is the caller's prompt_cache_breakpoint on this part.
	CacheBreakpoint *json.RawMessage `json:"prompt_cache_breakpoint,omitempty"`
}

type responsesFunctionCall struct {
	Type      string `json:"type"`
	CallID    string `json:"call_id"`
	Name      string `json:"name"`
	Arguments string `json:"arguments"`
}

// customCallItem is the type of a custom tool's call among the items of the
// Responses API, in its input and in its output.
const customCallItem = "custom_tool_call"

type responsesCustomCall struct {
	Type   string `json:"type"`
	CallID string `json:"call_id"`
	Name   string `json:"name"`
	Input  string `json:"input"`
}

// responsesFunctionCallOutput is a call's result, of a custom tool's call too.
type responsesFunctionCallOutput struct {
	Type   string `json:"type"`
	CallID string `json:"call_id"`
	Output any    `json:"output"` // text, or a list of responsesContent
}

type responsesFunctionTool struct {
	Type        string          `json:"type"`
	Name        string          `json:"name"`
	Description string          `json:"description,omitempty"`
	Parameters  json.RawMessage `json:"parameters"`
	// Strict is always sent: the Responses API makes function tools strict by
	// default, and chat completions do not, so most tool schemas fail it.
	Strict bool `json:"strict"`
}

// toResponsesRequest translates a chat request into a Responses API request.
// stop has no Responses equivalent and is not sent; neither are n, seed,
// presence/frequency penalties, logit_bias, logprobs, modalities, audio or
// other unknown fields. A tool, tool choice, tool call or content part the
// Responses API cannot be sent in chat shape is refused with a 400 rather than
// forwarded or dropped.
func toResponsesRequest(req *models.ChatCompletionRequest, stream bool) (*responsesRequest, *models.APIError) {
	return responsesRequestFor(req, stream, resolveModelName(req.Model), toolRouteOf)
}

// responsesRequestFor is toResponsesRequest for a host that knows the model as model
// and takes its tools by route.
func responsesRequestFor(req *models.ChatCompletionRequest, stream bool, model string, route func(string) ToolRoute) (_ *responsesRequest, apiErr *models.APIError) {
	// Word the remedy for the route the caller used: only a caller's own chat
	// request can set reasoning_effort.
	defer func() {
		if apiErr != nil && apiErr.Code == unsupportedCode {
			apiErr.Message = overResponsesReason(route(model)) + apiErr.Message + overResponsesRemedy(req, route(model))
		}
	}()
	out := &responsesRequest{
		Model:       model,
		Temperature: req.Temperature,
		TopP:        req.TopP,
		User:        req.User,
		ServiceTier: req.ServiceTier,
		Stream:      stream,
	}
	out.MaxOutputTokens = req.MaxCompletionTokens
	if out.MaxOutputTokens == nil {
		out.MaxOutputTokens = req.MaxTokens
	}
	if req.ParallelToolCalls != nil {
		out.ParallelToolCalls = req.ParallelToolCalls
	} else if raw, ok := req.Extra["parallel_tool_calls"]; ok {
		var parallel bool
		if json.Unmarshal(raw, &parallel) == nil {
			out.ParallelToolCalls = &parallel
		}
	}
	if effort := reasoningEffort(req); effort != "" {
		out.Reasoning = &responsesReasoning{Effort: effort}
	}
	if raw, ok := req.Extra["store"]; ok {
		var store bool
		if json.Unmarshal(raw, &store) == nil {
			out.Store = store
		}
	}

	out.PromptCacheKey = req.Extra["prompt_cache_key"]
	out.PromptCacheRetention = req.Extra["prompt_cache_retention"]
	out.PromptCacheOptions = req.Extra["prompt_cache_options"]
	out.Moderation = req.Extra["moderation"]
	out.SafetyIdentifier = req.Extra["safety_identifier"]
	out.Metadata = req.Extra["metadata"]

	// Tool refusals are terminal even when the same request also has a
	// content error that would ordinarily be eligible for failover.
	for _, t := range req.Tools {
		tool, ok := responsesChatTool(t)
		if !ok {
			return nil, unsupportedToolOverResponses("a tool that is neither a function nor a custom tool")
		}
		out.Tools = append(out.Tools, tool)
	}
	// Without tools a request comes here for its model alone. Its older functions field is
	// no less a set of tools, and must not get lost.
	if older, _ := req.OfferedTools(); len(req.Tools) == 0 && len(older) > 0 {
		return nil, unsupportedToolOverResponses(`the older "functions" field; send them as tools`)
	}
	choice, err := responsesToolChoice(req.ToolChoice)
	if err != nil {
		return nil, err
	}
	out.ToolChoice = choice
	messages := common.WithJSONWord(req, models.MessagesFor(models.RouteResponses, req))
	// The result of a custom call is an item of its own kind, and a tool message does
	// not say of which kind its call was. Hosts use an id again: the latest call counts.
	customCalls := map[string]bool{}
	for _, m := range messages {
		if m.Role == "assistant" {
			for _, tc := range m.ToolCalls {
				if !tc.IsCustom() && tc.Type != "" && tc.Type != "function" {
					return nil, unsupportedToolOverResponses("a tool call that is neither a function's nor a custom tool's")
				}
				customCalls[tc.ID] = tc.IsCustom()
			}
		}
		items, err := responsesInput(m, customCalls)
		if err != nil {
			return nil, err
		}
		out.Input = append(out.Input, items...)
	}
	format := responsesTextFormat(req.ResponseFormat)
	verbosity := req.Extra["verbosity"]
	if format != nil || verbosity != nil {
		out.Text = &responsesText{Format: format, Verbosity: verbosity}
	}
	return out, nil
}

func logResponsesDrops(req *models.ChatCompletionRequest) {
	if drops := models.ResponsesOmittedParams(req); len(drops) > 0 {
		slog.Warn("responses route drops chat-only parameters", "parameters", drops)
	}
}

// unsupportedOverResponses is the 400 for a request that must go over the
// Responses API but carries something only chat completions can take.
func unsupportedOverResponses(what string) *models.APIError {
	return models.ErrBadRequest(unsupportedCode, unsupportedOverResponsesMessage(what))
}

func unsupportedToolOverResponses(what string) *models.APIError {
	return models.ErrToolRefusal(unsupportedCode, unsupportedOverResponsesMessage(what))
}

func unsupportedOverResponsesMessage(what string) string {
	return fmt.Sprintf("only over the Responses API, which cannot carry %s.", what)
}

// overResponsesReason says why the request goes over the Responses API, in front of
// unsupportedOverResponsesMessage.
func overResponsesReason(route ToolRoute) string {
	if route == NotOnChat {
		return "This model is served "
	}
	reason := "This request has tools for a model that takes them "
	switch route {
	case ToolsWithoutEffort:
		return reason + "beside a reasoning effort "
	case ToolsOnlyWithNone:
		return reason + "with reasoning "
	}
	return reason
}

const unsupportedCode = "unsupported_over_responses"

// overResponsesRemedy is the advice for a request the Responses route cannot
// carry, for the route the caller used. With reasoning_effort "none" most models
// keep the request on chat completions as sent, unless it was refused with that.
func overResponsesRemedy(req *models.ChatCompletionRequest, route ToolRoute) string {
	if route == NotOnChat {
		return " Remove it from the request."
	}
	if req.TranslatedFrom != "" || route == ToolsOnResponses || reasoningEffort(req) == effortNone {
		return " Remove it from the request, or send it without tools."
	}
	return ` Remove it, or set reasoning_effort to "none" to keep the request on chat completions.`
}

// toolType names a tool's type for an error message.
func toolType(t models.Tool) string {
	if t.Type != "" {
		return t.Type
	}
	var named map[string]json.RawMessage
	if json.Unmarshal(t.Raw, &named) == nil {
		for key := range named {
			return key
		}
	}
	return "non-function"
}

// defaultJSONSchemaName names a json_schema format that came without a name.
const defaultJSONSchemaName = "response"

// responsesTextFormat translates a chat response_format into a Responses text
// format. A type the Responses API does not take is not sent.
func responsesTextFormat(rf *models.ResponseFormat) json.RawMessage {
	if rf == nil {
		return nil
	}
	switch rf.Type {
	case "text", "json_object":
		b, _ := json.Marshal(struct {
			Type string `json:"type"`
		}{rf.Type})
		return b
	case "json_schema":
		var js struct {
			Name        string          `json:"name"`
			Description string          `json:"description"`
			Schema      json.RawMessage `json:"schema"`
			Strict      *bool           `json:"strict"`
		}
		if len(rf.JSONSchema) > 0 {
			_ = json.Unmarshal(rf.JSONSchema, &js)
		}
		if string(js.Schema) == "null" {
			js.Schema = nil
		}
		// The Responses API requires a name. Chat clients that build the
		// schema themselves (the GenAI translator, for one) may leave it out.
		if js.Name == "" {
			js.Name = defaultJSONSchemaName
		}
		b, _ := json.Marshal(responsesJSONSchemaFormat{
			Type:        "json_schema",
			Name:        js.Name,
			Description: js.Description,
			Schema:      js.Schema,
			Strict:      js.Strict != nil && *js.Strict,
		})
		return b
	}
	return nil
}

// responsesInput translates one chat message into Responses input items. customCalls
// says of the ids of the calls before m which are custom tools'.
func responsesInput(m models.Message, customCalls map[string]bool) ([]any, *models.APIError) {
	switch m.Role {
	case "tool":
		output, err := toolOutput(m)
		if err != nil {
			return nil, err
		}
		kind := "function_call_output"
		if customCalls[m.ToolCallID] {
			kind = "custom_tool_call_output"
		}
		return []any{responsesFunctionCallOutput{
			Type:   kind,
			CallID: m.ToolCallID,
			Output: output,
		}}, nil
	case "assistant":
		content, err := assistantContent(m.Content)
		if err != nil {
			return nil, err
		}
		var items []any
		if len(content) > 0 {
			items = append(items, responsesMessage{Type: "message", Role: "assistant", Content: content})
		}
		for _, tc := range m.ToolCalls {
			if tc.IsCustom() {
				items = append(items, responsesCustomCall{
					Type:   customCallItem,
					CallID: tc.ID,
					Name:   tc.Function.Name,
					Input:  tc.Function.Arguments,
				})
				continue
			}
			items = append(items, responsesFunctionCall{
				Type:      "function_call",
				CallID:    tc.ID,
				Name:      tc.Function.Name,
				Arguments: tc.Function.Arguments,
			})
		}
		return items, nil
	default:
		content, err := inputContent(m.Content)
		if err != nil {
			return nil, err
		}
		return []any{responsesMessage{Type: "message", Role: m.Role, Content: content}}, nil
	}
}

// chatContentPart is one part of a chat message's array content.
type chatContentPart struct {
	Type     string `json:"type"`
	Text     string `json:"text"`
	Refusal  string `json:"refusal"`
	ImageURL *struct {
		URL    string `json:"url"`
		Detail string `json:"detail"`
	} `json:"image_url"`
	File *struct {
		FileData string `json:"file_data"`
		FileID   string `json:"file_id"`
		Filename string `json:"filename"`
	} `json:"file"`
	CacheBreakpoint *json.RawMessage `json:"prompt_cache_breakpoint"`
}

// contentParts reads chat content: a string is one text part. ok is false for
// content that is neither a string nor an array of parts.
func contentParts(raw json.RawMessage) (parts []chatContentPart, ok bool) {
	if len(raw) == 0 || string(raw) == "null" {
		return nil, true
	}
	var text string
	if json.Unmarshal(raw, &text) == nil {
		return []chatContentPart{{Type: "text", Text: text}}, true
	}
	if json.Unmarshal(raw, &parts) != nil {
		return nil, false
	}
	return parts, true
}

// badContent is the 400 for content that is neither a string nor an array of
// well-formed parts, naming the first part that does not decode, as chat
// completions refuses it. Its raw JSON is never sent on as text.
func badContent(raw json.RawMessage) *models.APIError {
	var items []json.RawMessage
	if json.Unmarshal(raw, &items) == nil {
		for i, item := range items {
			var part chatContentPart
			if json.Unmarshal(item, &part) != nil {
				var typed struct {
					Type string `json:"type"`
				}
				_ = json.Unmarshal(item, &typed)
				return models.ErrBadRequest("invalid_content", fmt.Sprintf("content part %d (type %q) has the wrong shape", i, typed.Type))
			}
		}
	}
	return models.ErrBadRequest("invalid_content", "message content must be a string or an array of content parts")
}

// inputContent translates the content of a user, system or developer message
// into Responses input content: text, images and files. Any other part (audio,
// say) is refused rather than dropped.
func inputContent(raw json.RawMessage) ([]responsesContent, *models.APIError) {
	parts, ok := contentParts(raw)
	if !ok {
		return nil, badContent(raw)
	}
	out := make([]responsesContent, 0, len(parts))
	for _, part := range parts {
		switch {
		case part.Type == "text":
			if part.Text != "" {
				out = append(out, responsesContent{Type: "input_text", Text: part.Text, CacheBreakpoint: part.CacheBreakpoint})
			}
		case part.Type == "image_url" && part.ImageURL != nil:
			detail := part.ImageURL.Detail
			if detail == "" {
				detail = "auto"
			}
			out = append(out, responsesContent{Type: "input_image", ImageURL: part.ImageURL.URL, Detail: detail, CacheBreakpoint: part.CacheBreakpoint})
		case part.Type == "file" && part.File != nil && (part.File.FileData != "" || part.File.FileID != ""):
			out = append(out, responsesContent{
				Type:     "input_file",
				FileData: part.File.FileData,
				FileID:   part.File.FileID,
				Filename: part.File.Filename,

				CacheBreakpoint: part.CacheBreakpoint,
			})
		default:
			return nil, unsupportedOverResponses(fmt.Sprintf("a %q content part", part.Type))
		}
	}
	return out, nil
}

// assistantContent translates an assistant message's content into Responses
// output content: text and refusals.
func assistantContent(raw json.RawMessage) ([]responsesContent, *models.APIError) {
	parts, ok := contentParts(raw)
	if !ok {
		return nil, badContent(raw)
	}
	var out []responsesContent
	for _, part := range parts {
		switch part.Type {
		case "text":
			if part.Text != "" {
				out = append(out, responsesContent{Type: "output_text", Text: part.Text})
			}
		case "refusal":
			if part.Refusal != "" {
				out = append(out, responsesContent{Type: "refusal", Refusal: part.Refusal})
			}
		default:
			return nil, unsupportedOverResponses(fmt.Sprintf("a %q content part in an assistant message", part.Type))
		}
	}
	return out, nil
}

// toolOutput is what a function call output carries: text, or a list when the
// result has pictures or files in it.
func toolOutput(m models.Message) (any, *models.APIError) {
	if models.HasMedia(m) {
		return inputContent(m.Content)
	}
	return toolOutputText(m.Content)
}

// toolOutputText joins the text of a tool message.
func toolOutputText(raw json.RawMessage) (string, *models.APIError) {
	parts, ok := contentParts(raw)
	if !ok {
		return "", badContent(raw)
	}
	var sb strings.Builder
	for _, part := range parts {
		if part.Type != "text" {
			return "", unsupportedOverResponses(fmt.Sprintf("a %q content part in a tool message", part.Type))
		}
		sb.WriteString(part.Text)
	}
	return sb.String(), nil
}

// responsesCustomTool is a custom tool as the Responses API takes it: what chat
// completions have in custom, and in format.grammar, stands a level higher.
type responsesCustomTool struct {
	Type        string          `json:"type"`
	Name        string          `json:"name"`
	Description string          `json:"description,omitempty"`
	Format      json.RawMessage `json:"format,omitempty"`
}

func responsesToolOfCustom(custom models.CustomTool) json.RawMessage {
	tool := responsesCustomTool{Type: models.ToolTypeCustom, Name: custom.Name, Description: custom.Description, Format: custom.Format}
	var format struct {
		Type    string `json:"type"`
		Grammar *struct {
			Syntax     string `json:"syntax"`
			Definition string `json:"definition"`
		} `json:"grammar"`
	}
	if json.Unmarshal(custom.Format, &format) == nil && format.Grammar != nil {
		tool.Format, _ = json.Marshal(struct {
			Type       string `json:"type"`
			Syntax     string `json:"syntax"`
			Definition string `json:"definition"`
		}{format.Type, format.Grammar.Syntax, format.Grammar.Definition})
	}
	b, _ := json.Marshal(tool)
	return b
}

// responsesChatTool translates a chat function tool or custom tool; ok is false for
// any other kind. (Not responsesTool: servertool_usage.go declares that type.)
func responsesChatTool(t models.Tool) (_ json.RawMessage, ok bool) {
	if custom, ok := t.Custom(); ok {
		return responsesToolOfCustom(custom), true
	}
	if !isFunctionTool(t) {
		return nil, false
	}
	params := t.Function.Parameters
	if len(params) == 0 || string(params) == "null" {
		params = json.RawMessage(`{"type":"object","properties":{}}`)
	}
	tool := responsesFunctionTool{
		Type:        "function",
		Name:        t.Function.Name,
		Description: t.Function.Description,
		Parameters:  params,
		Strict:      t.Function.Strict != nil && *t.Function.Strict,
	}
	b, _ := json.Marshal(tool)
	return b, true
}

// responsesToolChoice translates a chat tool_choice. The modes are the same
// strings; a named function or custom tool moves its name up a level, and so do
// allowed_tools. Any other object is refused rather than sent in chat shape.
func responsesToolChoice(raw json.RawMessage) (json.RawMessage, *models.APIError) {
	if len(raw) == 0 || string(raw) == "null" {
		return nil, nil
	}
	var mode string
	if json.Unmarshal(raw, &mode) == nil {
		switch mode {
		case "none", "auto", "required":
			return raw, nil
		}
		return nil, unsupportedToolOverResponses("this tool_choice mode")
	}
	var named struct {
		Type     string `json:"type"`
		Name     string `json:"name"`
		Function struct {
			Name string `json:"name"`
		} `json:"function"`
		Custom struct {
			Name string `json:"name"`
		} `json:"custom"`
	}
	if err := json.Unmarshal(raw, &named); err != nil {
		return nil, unsupportedToolOverResponses("this tool_choice")
	}
	if named.Type == models.ToolTypeCustom && named.Custom.Name != "" {
		b, _ := json.Marshal(struct {
			Type string `json:"type"`
			Name string `json:"name"`
		}{named.Type, named.Custom.Name})
		return b, nil
	}
	if named.Type == "function" {
		if named.Name != "" && named.Function.Name != "" && named.Name != named.Function.Name {
			return nil, models.ErrToolRefusal("invalid_tool_choice", "unsupported tool_choice")
		}
		if named.Function.Name != "" {
			b, _ := json.Marshal(struct {
				Type string `json:"type"`
				Name string `json:"name"`
			}{"function", named.Function.Name})
			return b, nil
		}
	}
	if named.Type == "allowed_tools" {
		return responsesAllowedTools(raw)
	}
	return nil, unsupportedToolOverResponses("this tool_choice")
}

// responsesAllowedTools translates an allowed_tools tool_choice that lists
// functions and custom tools: the mode and the tools move up a level, and each
// tool's name with them. Any other entry is refused.
func responsesAllowedTools(raw json.RawMessage) (json.RawMessage, *models.APIError) {
	var chat struct {
		AllowedTools struct {
			Mode  string `json:"mode"`
			Tools []struct {
				Type     string `json:"type"`
				Name     string `json:"name"`
				Function struct {
					Name string `json:"name"`
				} `json:"function"`
				Custom struct {
					Name string `json:"name"`
				} `json:"custom"`
			} `json:"tools"`
		} `json:"allowed_tools"`
	}
	if json.Unmarshal(raw, &chat) != nil || (chat.AllowedTools.Mode != "auto" && chat.AllowedTools.Mode != "required") {
		return nil, unsupportedToolOverResponses("this allowed_tools tool_choice")
	}
	type tool struct {
		Type string `json:"type"`
		Name string `json:"name"`
	}
	out := struct {
		Type  string `json:"type"`
		Mode  string `json:"mode"`
		Tools []tool `json:"tools"`
	}{Type: "allowed_tools", Mode: chat.AllowedTools.Mode, Tools: []tool{}}
	for _, t := range chat.AllowedTools.Tools {
		if t.Type == models.ToolTypeCustom && t.Custom.Name != "" {
			out.Tools = append(out.Tools, tool{Type: t.Type, Name: t.Custom.Name})
			continue
		}
		if t.Name != "" && t.Function.Name != "" && t.Name != t.Function.Name {
			return nil, models.ErrToolRefusal("invalid_tool_choice", "unsupported tool_choice")
		}
		name := t.Function.Name
		if name == "" {
			name = t.Name
		}
		if t.Type != "function" || name == "" {
			return nil, unsupportedToolOverResponses("a tool in allowed_tools that is neither a function nor a custom tool")
		}
		out.Tools = append(out.Tools, tool{Type: "function", Name: name})
	}
	b, _ := json.Marshal(out)
	return b, nil
}

// ── response ───────────────────────────────────────────────────────────────

type responsesResponse struct {
	ID                string                `json:"id"`
	Model             string                `json:"model"`
	CreatedAt         int64                 `json:"created_at"`
	Status            string                `json:"status"`
	IncompleteDetails *responsesIncomplete  `json:"incomplete_details"`
	Output            []responsesOutputItem `json:"output"`
	Usage             *responsesUsage       `json:"usage"`
	ServiceTier       string                `json:"service_tier"`
	Error             *responsesError       `json:"error"`
	// Moderation is what the caller's moderation found.
	Moderation *struct {
		Input  json.RawMessage `json:"input"`
		Output json.RawMessage `json:"output"`
	} `json:"moderation"`
}

// chatExtra is the answer's fields that a chat completion has under the same name:
// moderation, whose one result is a list there.
func (r *responsesResponse) chatExtra() map[string]json.RawMessage {
	if r.Moderation == nil {
		return nil
	}
	asChat := func(raw json.RawMessage) json.RawMessage {
		var found struct {
			Type  string `json:"type"`
			Model string `json:"model"`
		}
		if json.Unmarshal(raw, &found) != nil || found.Type != "moderation_result" {
			return raw // an error has one shape on both
		}
		b, _ := json.Marshal(map[string]any{"type": "moderation_results", "model": found.Model, "results": []json.RawMessage{raw}})
		return b
	}
	b, err := json.Marshal(map[string]json.RawMessage{"input": asChat(r.Moderation.Input), "output": asChat(r.Moderation.Output)})
	if err != nil {
		return nil
	}
	return map[string]json.RawMessage{"moderation": b}
}

type responsesIncomplete struct {
	Reason string `json:"reason"`
}

type responsesError struct {
	Type    string `json:"type"`
	Code    string `json:"code"`
	Message string `json:"message"`
}

type responsesOutputItem struct {
	Type      string `json:"type"`
	ID        string `json:"id"`
	CallID    string `json:"call_id"`
	Name      string `json:"name"`
	Arguments string `json:"arguments"`
	// Input is the free text of a custom tool's call.
	Input   json.RawMessage `json:"input"`
	Content []struct {
		Type    string `json:"type"`
		Text    string `json:"text"`
		Refusal string `json:"refusal"`
	} `json:"content"`
	Summary []struct {
		Type string `json:"type"`
		Text string `json:"text"`
	} `json:"summary"`
}

// call is the call that the item holds; ok is false when it is another item.
func (i responsesOutputItem) call() (call models.ToolCall, ok bool) {
	call = models.ToolCall{ID: i.CallID, Type: "function", Function: models.FunctionCall{Name: i.Name, Arguments: i.Arguments}}
	if i.Type == customCallItem {
		call.Type = models.ToolTypeCustom
		if json.Unmarshal(i.Input, &call.Function.Arguments) != nil {
			call.Function.Arguments = string(i.Input) // not a text: as it came
		}
	}
	return call, i.Type == customCallItem || i.Type == "function_call"
}

type responsesUsage struct {
	InputTokens        models.ReportedCount `json:"input_tokens"`
	OutputTokens       models.ReportedCount `json:"output_tokens"`
	TotalTokens        models.ReportedCount `json:"total_tokens"`
	InputTokensDetails *struct {
		CachedTokens models.ReportedCount `json:"cached_tokens"`
		// CacheWriteTokens is no count for a model that does not report it.
		CacheWriteTokens models.ReportedCount `json:"cache_write_tokens"`
		// CacheWriteTokensDetails is raw JSON so malformed or non-object
		// payloads from an upstream never fail the whole usage unmarshal.
		CacheWriteTokensDetails json.RawMessage `json:"cache_write_tokens_details,omitempty"`
	} `json:"input_tokens_details"`
	OutputTokensDetails *struct {
		ReasoningTokens models.ReportedCount `json:"reasoning_tokens"`
	} `json:"output_tokens_details"`
}

// UnmarshalJSON never fails: a usage of another form reports nothing, and does not cost
// the answer.
func (u *responsesUsage) UnmarshalJSON(data []byte) error {
	type plain responsesUsage
	var read plain
	if json.Unmarshal(data, &read) == nil {
		*u = responsesUsage(read)
	}
	return nil
}

// toChat translates a Responses API response into a chat completion. An output
// item that is a call of another kind than a function's or a custom tool's cannot be
// answered in chat shape; it fails the call rather than being dropped.
func (r *responsesResponse) toChat() (*models.ChatCompletionResponse, error) {
	msg := models.Message{Role: "assistant"}
	var text strings.Builder
	var reasoning strings.Builder
	for _, item := range r.Output {
		if err := checkOutputItem(item.Type); err != nil {
			return nil, err
		}
		if call, ok := item.call(); ok {
			msg.ToolCalls = append(msg.ToolCalls, call)
		} else {
			switch item.Type {
			case "message":
				for _, c := range item.Content {
					text.WriteString(c.Text)
					text.WriteString(c.Refusal)
				}
			case "reasoning":
				for _, s := range item.Summary {
					if s.Text != "" {
						if reasoning.Len() > 0 {
							reasoning.WriteString("\n")
						}
						reasoning.WriteString(s.Text)
					}
				}
			}
		}
	}
	if reasoning.Len() > 0 {
		msg.ReasoningContent = reasoning.String()
	}
	if text.Len() > 0 || len(msg.ToolCalls) == 0 {
		msg.Content, _ = json.Marshal(text.String())
	}
	return &models.ChatCompletionResponse{
		ID:      r.ID,
		Object:  "chat.completion",
		Created: r.CreatedAt,
		Model:   r.Model,
		Choices: []models.Choice{{
			Message:      msg,
			FinishReason: r.finishReason(len(msg.ToolCalls) > 0),
		}},
		Usage: r.chatUsage(),
		Extra: r.chatExtra(),
	}, nil
}

// checkOutputItem fails an output item the chat answer cannot carry: a call of
// another kind than a function's or a custom tool's (web search, ...). Reasoning and
// messages are carried or have nothing to carry.
func checkOutputItem(itemType string) *models.APIError {
	if itemType != "function_call" && itemType != customCallItem && strings.HasSuffix(itemType, "_call") {
		return models.ErrUpstreamProvider(http.StatusBadGateway, fmt.Sprintf(
			"the Responses API answered with a %q item, which a chat completion cannot carry", itemType))
	}
	return nil
}

// finishReason is the chat finish reason for a response that ended.
func (r *responsesResponse) finishReason(calledTools bool) string {
	if r.Status == "incomplete" {
		if r.IncompleteDetails != nil {
			switch r.IncompleteDetails.Reason {
			case "max_output_tokens":
				return "length"
			case "content_filter":
				return "content_filter"
			}
		}
		return "length"
	}
	if calledTools {
		return "tool_calls"
	}
	return "stop"
}

// chatUsage is the answer's usage with the service tier that the answer names.
func (r *responsesResponse) chatUsage() *models.Usage {
	usage := r.Usage.toChat()
	if usage != nil {
		usage.ServiceTier = r.ServiceTier
	}
	return usage
}

func (u *responsesUsage) toChat() *models.Usage {
	if u == nil {
		return nil
	}
	// ReportedUsage keeps that the provider reported these counts. Without that they are
	// taken for missing, and an estimate from the visible text replaces them.
	usage := models.ReportedUsage(u.InputTokens, u.OutputTokens, u.TotalTokens)
	if details := u.InputTokensDetails; details != nil {
		b, _ := json.Marshal(struct {
			CachedTokens     int  `json:"cached_tokens"`
			CacheWriteTokens *int `json:"cache_write_tokens,omitempty"`
		}{details.CachedTokens.Int(), details.CacheWriteTokens.Pointer()})
		raw := json.RawMessage(b)
		usage.PromptTokensDetails = &raw
		usage.PromptDetails.CachedTokens = details.CachedTokens.Int()
		usage.PromptDetails.CacheWriteTokens = details.CacheWriteTokens.Int()
		if len(details.CacheWriteTokensDetails) > 0 {
			var byLifetime struct {
				HalfDay int `json:"ttl_12h_tokens"`
			}
			if json.Unmarshal(details.CacheWriteTokensDetails, &byLifetime) == nil && byLifetime.HalfDay > 0 {
				usage.HalfDayWriteTokens = byLifetime.HalfDay
			}
		}
	}
	if u.OutputTokensDetails != nil {
		reasoning := u.OutputTokensDetails.ReasoningTokens.Int()
		raw := json.RawMessage(fmt.Sprintf(`{"reasoning_tokens":%d}`, reasoning))
		usage.CompletionTokensDetails = &raw
		usage.CompletionDetails.ReasoningTokens = reasoning
	}
	return usage
}

// ── stream ─────────────────────────────────────────────────────────────────

// responsesStreamEvent holds the fields of every Responses stream event this
// translation reads; each event type fills its own.
type responsesStreamEvent struct {
	Type     string               `json:"type"`
	Delta    string               `json:"delta"`
	ItemID   string               `json:"item_id"`
	Item     *responsesOutputItem `json:"item"`
	Response *responsesResponse   `json:"response"`
	Code     string               `json:"code"`
	Message  string               `json:"message"`
	Error    *responsesError      `json:"error"` // where Azure has an error event's code and message
}

// responsesStreamConverter translates Responses stream events into chat
// completion chunks.
type responsesStreamConverter struct {
	model   string
	created int64
	id      string
	// toolIndex numbers calls in the order they start, as chat tool_calls deltas
	// are numbered; keyed by output item ID.
	toolIndex map[string]int
	done      bool
	answered  bool // a part of the answer went out
	// refused is the error of an item that a chat answer cannot carry. It ends the
	// stream when the response has told what it used, or after refusedUsageWait.
	refused *models.APIError
	// secrets are the credentials the request was sent with, removed exactly
	// from a failed response's message.
	secrets []string
}

func (c *responsesStreamConverter) chunk(delta models.Delta, finish *string) models.StreamChunk {
	return models.StreamChunk{
		ID:      c.id,
		Object:  "chat.completion.chunk",
		Created: c.created,
		Model:   c.model,
		Choices: []models.StreamChoice{{Delta: delta, FinishReason: finish}},
	}
}

// refusedUsageWait is how long a stream goes on after an item that a chat answer cannot
// carry, for the usage that its last event tells.
var refusedUsageWait = 3 * time.Second

// withUse is err with what the response used until then, which is what the call costs,
// once the caller got a part of it. A call that failed before that can go to another
// provider.
func (c *responsesStreamConverter) withUse(err *models.APIError, resp *responsesResponse) *models.APIError {
	if !c.answered || resp == nil {
		return err
	}
	return err.WithUsage(resp.ID, resp.chatUsage())
}

// callChunk starts the call of an output item, of which the stream had said nothing.
func (c *responsesStreamConverter) callChunk(item *responsesOutputItem, call models.ToolCall) models.StreamChunk {
	if c.toolIndex == nil {
		c.toolIndex = map[string]int{}
	}
	index := len(c.toolIndex)
	c.toolIndex[item.ID] = index
	return c.chunk(models.Delta{ToolCalls: []models.ToolCallDelta{{
		Index:    index,
		ID:       call.ID,
		Type:     call.Type,
		Custom:   call.IsCustom(),
		Function: &models.FunctionCallDelta{Name: call.Function.Name, Arguments: call.Function.Arguments},
	}}}, nil)
}

// convert translates one event. It returns the error a failed response ends
// with, and sets done after the terminal event.
func (c *responsesStreamConverter) convert(ev *responsesStreamEvent) ([]models.StreamChunk, *models.APIError) {
	if c.refused != nil {
		switch ev.Type {
		case "response.completed", "response.incomplete", "response.failed", "error":
		default:
			return nil, nil // nothing more goes out
		}
	}
	switch ev.Type {
	case "response.created":
		if ev.Response != nil {
			c.id = ev.Response.ID
			if ev.Response.Model != "" {
				c.model = ev.Response.Model
			}
		}
		ack := c.chunk(models.Delta{Role: "assistant"}, nil)
		ack.Acknowledgement = true
		if ev.Response != nil {
			ack.ServiceTier = ev.Response.ServiceTier
		}
		return []models.StreamChunk{ack}, nil

	case "response.output_text.delta", "response.refusal.delta":
		delta := ev.Delta
		return []models.StreamChunk{c.chunk(models.Delta{Content: &delta}, nil)}, nil

	case "response.output_item.added":
		if ev.Item == nil {
			return nil, nil
		}
		if err := checkOutputItem(ev.Item.Type); err != nil {
			if c.refused = err; c.answered {
				return nil, nil
			}
			c.done = true
			return nil, err
		}
		call, ok := ev.Item.call()
		if !ok {
			return nil, nil
		}
		return []models.StreamChunk{c.callChunk(ev.Item, call)}, nil

	case "response.function_call_arguments.delta", "response.custom_tool_call_input.delta":
		index, ok := c.toolIndex[ev.ItemID]
		if !ok {
			return nil, nil
		}
		return []models.StreamChunk{c.chunk(models.Delta{ToolCalls: []models.ToolCallDelta{{
			Index:    index,
			Custom:   ev.Type == "response.custom_tool_call_input.delta",
			Function: &models.FunctionCallDelta{Arguments: ev.Delta},
		}}}, nil)}, nil

	case "response.completed", "response.incomplete":
		c.done = true
		resp := ev.Response
		if resp == nil {
			resp = &responsesResponse{}
		}
		if c.refused != nil {
			return nil, c.withUse(c.refused, resp)
		}
		// The final response lists every output item, including any the
		// stream never announced with output_item.added.
		var out []models.StreamChunk
		for _, item := range resp.Output {
			if err := checkOutputItem(item.Type); err != nil {
				return nil, c.withUse(err, resp)
			}
			// A call the stream never announced is carried here, as the
			// non-streaming answer carries it.
			call, ok := item.call()
			if _, seen := c.toolIndex[item.ID]; ok && !seen {
				out = append(out, c.callChunk(&item, call))
			}
		}
		finish := resp.finishReason(len(c.toolIndex) > 0)
		final := c.chunk(models.Delta{}, &finish)
		usage := models.StreamChunk{
			ID:      c.id,
			Object:  "chat.completion.chunk",
			Created: c.created,
			Model:   c.model,
			Choices: []models.StreamChoice{},
			Usage:   resp.chatUsage(),
			Extra:   resp.chatExtra(),

			ServiceTier: resp.ServiceTier,
		}
		return append(out, final, usage), nil

	case "response.failed":
		c.done = true
		msg := "response failed"
		if ev.Response != nil && ev.Response.Error != nil {
			msg = common.RedactProviderText(ev.Response.Error.Message, c.secrets...)
		}
		if c.refused != nil {
			return nil, c.withUse(c.refused, ev.Response)
		}
		return nil, c.withUse(models.ErrUpstreamProvider(http.StatusBadGateway, msg), ev.Response)

	case "error":
		c.done = true
		if c.refused != nil {
			return nil, c.refused
		}
		if ev.Error == nil {
			return nil, models.ErrUpstreamProvider(http.StatusBadGateway, common.RedactProviderText(ev.Message, c.secrets...))
		}
		status := http.StatusBadGateway
		if ev.Error.Type == "too_many_requests" {
			status = http.StatusTooManyRequests
		}
		apiErr := models.ErrUpstreamProvider(status, common.RedactProviderText(ev.Error.Message, c.secrets...))
		apiErr.Status, apiErr.FailoverAs502 = status, true
		if ev.Error.Code != "" {
			apiErr.Code = common.RedactProviderText(ev.Error.Code, c.secrets...)
			models.ReserveGatewayCode(apiErr)
		}
		return nil, apiErr
	}
	return nil, nil
}

// ChatRouteDrops names the settings omitted by a valid Responses attempt.
func (p *Provider) ChatRouteDrops(req *models.ChatCompletionRequest) (models.ChatRoute, []string) {
	if !p.ChatNeedsResponses(req) {
		route, drops := common.ChatCompletionsRouteDrops(req)
		return route, p.noteOneAnswer(req, drops)
	}
	return models.RouteResponses, p.overResponses().Drops(req)
}
