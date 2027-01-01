package anthropic

import (
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"slices"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/anthropicfmt"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// --- Anthropic native types ---

type anthropicRequest struct {
	Model         string                 `json:"model"`
	Messages      []anthropicMessage     `json:"messages"`
	System        any                    `json:"system,omitempty"`
	MaxTokens     int                    `json:"max_tokens"`
	Temperature   *float64               `json:"temperature,omitempty"`
	TopP          *float64               `json:"top_p,omitempty"`
	StopSequences []string               `json:"stop_sequences,omitempty"`
	Stream        bool                   `json:"stream,omitempty"`
	Tools         []json.RawMessage      `json:"tools,omitempty"`
	ToolChoice    *anthropicToolChoice   `json:"tool_choice,omitempty"`
	OutputConfig  *anthropicOutputConfig `json:"output_config,omitempty"`
	Thinking      json.RawMessage        `json:"thinking,omitempty"`
}

type anthropicOutputConfig struct {
	Format *anthropicOutputFormat `json:"format,omitempty"`
	Effort string                 `json:"effort,omitempty"`
}

type anthropicOutputFormat struct {
	Type   string          `json:"type"`
	Schema json.RawMessage `json:"schema,omitempty"`
}

type anthropicMessage struct {
	Role    string          `json:"role"`
	Content json.RawMessage `json:"content"`

	from *models.Message // the message of the request, the first one when several were joined
}

type anthropicContentBlock struct {
	Type         string          `json:"type"`
	Text         string          `json:"text,omitempty"`
	ID           string          `json:"id,omitempty"`
	Name         string          `json:"name,omitempty"`
	Input        json.RawMessage `json:"input,omitempty"`
	ToolUseID    string          `json:"tool_use_id,omitempty"`
	Content      json.RawMessage `json:"content,omitempty"`
	IsError      bool            `json:"is_error,omitempty"`
	Source       *imageSource    `json:"source,omitempty"`
	Thinking     string          `json:"thinking,omitempty"`
	Citations    json.RawMessage `json:"citations,omitempty"`
	CacheControl json.RawMessage `json:"cache_control,omitempty"`
}

type imageSource struct {
	Type      string `json:"type"`
	MediaType string `json:"media_type,omitempty"`
	Data      string `json:"data,omitempty"`
	URL       string `json:"url,omitempty"`
}

type anthropicTool struct {
	Name           string          `json:"name"`
	Description    string          `json:"description,omitempty"`
	InputSchema    json.RawMessage `json:"input_schema"`
	AllowedCallers []string        `json:"allowed_callers,omitempty"`
	Strict         *bool           `json:"strict,omitempty"`
	CacheControl   json.RawMessage `json:"cache_control,omitempty"`
}

type anthropicToolChoice struct {
	Type                   string `json:"type"`
	Name                   string `json:"name,omitempty"`
	DisableParallelToolUse bool   `json:"disable_parallel_tool_use,omitempty"`
}

type anthropicResponse struct {
	ID         string                  `json:"id"`
	Type       string                  `json:"type"`
	Model      string                  `json:"model"`
	Role       string                  `json:"role"`
	Content    []anthropicContentBlock `json:"content"`
	StopReason string                  `json:"stop_reason"`
	Usage      *anthropicUsage         `json:"usage"`
}

type anthropicUsage struct {
	// InputTokens counts only the input after the last cache breakpoint; the
	// cache reads and writes are counted apart.
	InputTokens              *int `json:"input_tokens"`
	CacheReadInputTokens     int  `json:"cache_read_input_tokens,omitempty"`
	CacheCreationInputTokens int  `json:"cache_creation_input_tokens,omitempty"`
	// CacheCreation splits the cache writes by lifetime. It is read apart, so
	// a malformed split does not fail the answer.
	CacheCreation json.RawMessage      `json:"cache_creation,omitempty"`
	OutputTokens  *int                 `json:"output_tokens"`
	ServerToolUse *anthropicServerTool `json:"server_tool_use,omitempty"`
	// Speed and InferenceGeo have prices of their own (models.AnthropicServiceTier).
	Speed        json.RawMessage `json:"speed,omitempty"`
	InferenceGeo json.RawMessage `json:"inference_geo,omitempty"`
}

// cacheSplit is the split of u's cache writes by lifetime: a 1-hour write
// costs more than a 5-minute one. Nil means none was stated, or not a usable
// one, and the writes are priced at the 5-minute rate.
func (u *anthropicUsage) cacheSplit() *models.CacheCreation {
	var split *models.CacheCreation
	if json.Unmarshal(u.CacheCreation, &split) != nil {
		return nil
	}
	return split
}

// toUsage maps Anthropic's usage to the OpenAI shape: prompt tokens count
// every input token, cache reads and writes included, as OpenAI's do, and
// the reads and writes go in prompt_tokens_details as cached_tokens and
// cache_write_tokens.
func (u *anthropicUsage) toUsage() *models.Usage {
	if u == nil {
		return nil
	}
	prompt := models.AddTokenCount(u.InputTokens, u.CacheReadInputTokens+u.CacheCreationInputTokens)
	usage := models.NewUsage(prompt, u.OutputTokens)
	usage.ServerToolUse = serverToolUsage(u.ServerToolUse)
	usage.PromptDetails.CachedTokens = u.CacheReadInputTokens
	usage.PromptDetails.CacheWriteTokens = u.CacheCreationInputTokens
	usage.CacheCreation = u.cacheSplit()
	usage.ServiceTier = models.AnthropicServiceTier(u.Speed, u.InferenceGeo)
	usage.MergeDetails()
	return usage
}

type anthropicServerTool struct {
	WebSearchRequests int `json:"web_search_requests,omitempty"`
}

// anthropicCitation is one web_search_result_location entry on a text block.
type anthropicCitation struct {
	Type      string `json:"type"`
	URL       string `json:"url,omitempty"`
	Title     string `json:"title,omitempty"`
	CitedText string `json:"cited_text,omitempty"`
}

type anthropicErrorResponse struct {
	Type  string               `json:"type"`
	Error anthropicErrorDetail `json:"error"`
}

type anthropicErrorDetail struct {
	Type    string `json:"type"`
	Message string `json:"message"`
}

// --- Translation functions ---

func translateRequest(req *models.ChatCompletionRequest) (*anthropicRequest, error) {
	ar := &anthropicRequest{
		Model:  resolveModelName(req.Model),
		Stream: req.Stream,
	}
	if models.ClaudeTakesSampling(req.Model) {
		ar.Temperature, ar.TopP = req.Temperature, req.TopP
	}

	// Set max_tokens (required by Anthropic).
	switch {
	case req.MaxTokens != nil:
		ar.MaxTokens = *req.MaxTokens
	case req.MaxCompletionTokens != nil:
		ar.MaxTokens = *req.MaxCompletionTokens
	default:
		ar.MaxTokens = 4096
	}

	// Parse stop sequences.
	if len(req.Stop) > 0 {
		var stops []string
		// Try as array of strings first.
		if err := json.Unmarshal(req.Stop, &stops); err != nil {
			// Try as single string.
			var single string
			if err := json.Unmarshal(req.Stop, &single); err == nil {
				stops = []string{single}
			}
		}
		ar.StopSequences = stops
	}

	// Extract system messages and convert remaining messages.
	var systemStrings []string
	var systemBlocks []anthropicContentBlock
	hasSystemCacheControl := false
	var turn *userTurn // the last message as read for joining, nil until that is needed
	// MessagesFor leaves the files in tool results out of this form.
	if req.AsBefore {
		for _, msg := range req.Messages {
			if err := rejectOpaqueFileIDs(msg.Content); err != nil {
				return nil, err
			}
		}
	}
	messages := models.MessagesFor(models.RouteMessages, req)
	for i, msg := range messages {
		// Checked after MessagesFor: it turns function messages into tool results and
		// leaves audio out of those.
		if err := rejectInputAudio(msg); err != nil {
			return nil, err
		}
		if msg.Role == "system" || msg.Role == "developer" {
			if err := rejectOpaqueFileIDs(msg.Content); err != nil {
				return nil, err
			}
			parts := extractTextParts(msg.Content)
			if len(parts) > 0 {
				joined := joinTextParts(parts)
				if joined != "" {
					systemStrings = append(systemStrings, joined)
				}
				for _, part := range parts {
					if len(part.CacheControl) > 0 {
						hasSystemCacheControl = true
					}
					systemBlocks = append(systemBlocks, anthropicContentBlock{
						Type:         "text",
						Text:         part.Text,
						CacheControl: part.CacheControl,
					})
				}
			}
			continue
		}

		am, err := translateMessage(msg)
		if err != nil {
			return nil, fmt.Errorf("translating message: %w", err)
		}
		am.from = &messages[i]
		// Anthropic represents OpenAI tool turns as user messages. Consecutive
		// tool results must be one user turn, and a tool result immediately
		// following a user turn belongs in that same turn. Keeping all blocks
		// together preserves parallel tool calls and avoids adjacent user turns,
		// which Anthropic rejects.
		var next *userTurn
		if last := len(ar.Messages) - 1; am.Role == "user" && last >= 0 && ar.Messages[last].Role == "user" {
			if turn == nil {
				turn = readUserTurn(ar.Messages[last].Content)
			}
			next = readUserTurn(am.Content)
			if turn.join(next) {
				ar.Messages[last].Content = turn.blocks
				continue
			}
		}
		ar.Messages, turn = append(ar.Messages, am), next
	}

	if hasSystemCacheControl {
		ar.System = systemBlocks
	} else if len(systemStrings) > 0 {
		ar.System = strings.Join(systemStrings, "\n\n")
	}

	allowed, err := models.ParseAllowedToolsChoice(req.ToolChoice)
	if err != nil {
		return nil, models.ErrToolRefusal("invalid_tool_choice", err.Error())
	}
	tools := req.Tools
	if allowed != nil {
		tools, err = allowed.Filter(tools)
		if err != nil {
			return nil, models.ErrToolRefusal("invalid_tool_choice", err.Error())
		}
	}

	// Translate tools.  A function tool is rebuilt in Anthropic's shape; a
	// server tool — web_search_20250305 and its successors, code_execution,
	// anything Anthropic runs itself — is forwarded byte for byte, because its
	// fields (max_uses, allowed_domains, user_location, allowed_callers) have
	// nowhere to live on the canonical struct.  Dropping it, which is what this
	// did before, left the model with no tool and no error to explain why.
	for _, t := range tools {
		if t.AllowedCallers != nil && len(t.AllowedCallers) == 0 {
			return nil, models.ErrToolRefusal("invalid_tool_policy", "allowed_callers must not be empty")
		}
		if t.Type == "function" {
			var mark json.RawMessage
			if models.TakesCacheMarks(models.RouteMessages, req) {
				mark = t.CacheMark.Control()
			}
			encoded, err := json.Marshal(anthropicTool{
				Name:           t.Function.Name,
				Description:    t.Function.Description,
				InputSchema:    models.FunctionSchema(t.Function.Parameters, t.Function.Strict),
				AllowedCallers: t.AllowedCallers,
				Strict:         t.Function.Strict,
				CacheControl:   mark,
			})
			if err != nil {
				return nil, fmt.Errorf("encoding tool %q: %w", t.Function.Name, err)
			}
			ar.Tools = append(ar.Tools, encoded)
			continue
		}
		if len(t.Raw) > 0 {
			ar.Tools = append(ar.Tools, t.Raw)
		}
	}

	// Restrict the declarations as well as the choice for allowed_tools.
	if allowed != nil {
		choiceType := "auto"
		if allowed.Mode == "required" {
			choiceType = "any"
		}
		ar.ToolChoice = &anthropicToolChoice{Type: choiceType}
	} else if len(req.ToolChoice) > 0 {
		tc, err := translateToolChoice(req.ToolChoice)
		if err != nil {
			return nil, models.ErrToolRefusal("invalid_tool_choice", err.Error())
		}
		ar.ToolChoice = tc
	}
	if ar.ToolChoice != nil && (ar.ToolChoice.Type == "any" || ar.ToolChoice.Type == "tool") && !models.ClaudeTakesForcedTool(req.Model) {
		// Leaving it out would change what the caller asked for.
		return nil, models.ErrToolRefusal("unsupported_tool_choice", "this model does not support a tool_choice that forces a tool call; use \"auto\" and name the tool in the prompt")
	}
	if req.ParallelToolCalls != nil && !*req.ParallelToolCalls && len(ar.Tools) > 0 && (ar.ToolChoice == nil || ar.ToolChoice.Type != "none") {
		if ar.ToolChoice == nil {
			ar.ToolChoice = &anthropicToolChoice{Type: "auto"}
		}
		ar.ToolChoice.DisableParallelToolUse = true
	}

	if schema := models.ClaudeAnswerSchema(req); len(schema) > 0 {
		ar.OutputConfig = &anthropicOutputConfig{
			Format: &anthropicOutputFormat{
				Type:   "json_schema",
				Schema: schema,
			},
		}
	}
	if effort := models.ClaudeEffort(req); effort != "" {
		if ar.OutputConfig == nil {
			ar.OutputConfig = &anthropicOutputConfig{}
		}
		ar.OutputConfig.Effort = effort
	}

	return ar, nil
}

// userTurn is a translated user message that others can join. Each message is decoded and
// encoded once, however many join.
type userTurn struct {
	blocks          json.RawMessage // the block array, nil when the content is not one
	marked, results bool            // it has a cache mark, a tool result
}

func readUserTurn(content json.RawMessage) *userTurn {
	blocks, ok := anthropicContentBlocks(content)
	if !ok {
		return &userTurn{}
	}
	encoded, err := json.Marshal(blocks)
	if err != nil {
		return &userTurn{}
	}
	return &userTurn{
		blocks:  encoded,
		marked:  slices.ContainsFunc(blocks, func(b anthropicContentBlock) bool { return len(b.CacheControl) > 0 }),
		results: slices.ContainsFunc(blocks, func(b anthropicContentBlock) bool { return b.Type == "tool_result" }),
	}
}

// join adds the blocks of next to t when both contents are block arrays (the normal
// representation emitted by this file). A quoted legacy string counts as a text block, so
// a tool result can still join it without changing its visible content. Unknown content
// stays a message of its own rather than being discarded.
func (t *userTurn) join(next *userTurn) bool {
	// Preserve explicit prompt-cache boundaries between ordinary user turns.
	// Tool results still merge across those boundaries, and ordinary adjacent
	// turns without cache markers are coalesced for Anthropic's role contract.
	if t.blocks == nil || next.blocks == nil || (t.marked || next.marked) && !t.results && !next.results {
		return false
	}
	if len(t.blocks) == len("[]") {
		t.blocks = next.blocks
	} else if len(next.blocks) > len("[]") {
		t.blocks = append(append(t.blocks[:len(t.blocks)-1], ','), next.blocks[1:]...)
	}
	t.marked, t.results = t.marked || next.marked, t.results || next.results
	return true
}

func anthropicContentBlocks(raw json.RawMessage) ([]anthropicContentBlock, bool) {
	trimmed := strings.TrimSpace(string(raw))
	if trimmed == "" || trimmed == "null" {
		return []anthropicContentBlock{}, true
	}
	if strings.HasPrefix(trimmed, "[") {
		var blocks []anthropicContentBlock
		if err := json.Unmarshal(raw, &blocks); err != nil {
			return nil, false
		}
		return blocks, true
	}
	var text string
	if err := json.Unmarshal(raw, &text); err == nil {
		return []anthropicContentBlock{{Type: "text", Text: text}}, true
	}
	return nil, false
}

func translateMessage(msg models.Message) (anthropicMessage, error) {
	am := anthropicMessage{
		Role: msg.Role,
	}

	// Handle tool result messages.
	if msg.Role == "tool" {
		am.Role = "user"
		block := anthropicContentBlock{
			Type:         "tool_result",
			ToolUseID:    common.SanitizeToolID(msg.ToolCallID),
			CacheControl: msg.BlockMark(0).Control(),
		}
		blocks, err := translateVisionContent(msg.Content)
		if err != nil {
			return anthropicMessage{}, err
		}
		blocks = slices.DeleteFunc(blocks, func(b anthropicContentBlock) bool { return b.Type == "text" && b.Text == "" })
		if len(blocks) == 0 {
			blocks = textBlocksPreservingCacheControl(extractTextParts(msg.Content))
		}
		if msg.IsError {
			// A result with is_error has to have content, and text only.
			media := slices.ContainsFunc(blocks, func(b anthropicContentBlock) bool { return b.Type != "text" })
			if media || len(blocks) == 0 {
				blocks = slices.Insert(blocks, 0, anthropicContentBlock{Type: "text", Text: "The tool reported an error."})
			}
			block.IsError = !media
		}
		if len(blocks) > 0 {
			block.Content, _ = json.Marshal(blocks)
		}
		content, _ := json.Marshal([]anthropicContentBlock{block})
		am.Content = content
		return am, nil
	}

	// Handle assistant messages with tool calls.
	if msg.Role == "assistant" && len(msg.ToolCalls) > 0 {
		if err := rejectOpaqueFileIDs(msg.Content); err != nil {
			return anthropicMessage{}, err
		}
		var blocks []anthropicContentBlock

		// Add text content if present.
		if parts := extractTextParts(msg.Content); len(parts) > 0 {
			blocks = append(blocks, textBlocksPreservingCacheControl(parts)...)
		}

		// Add tool use blocks.
		for i, tc := range msg.ToolCalls {
			input := json.RawMessage(strings.TrimSpace(tc.Function.Arguments))
			// Empty or malformed arguments must not discard the assistant's
			// content when the tool use blocks are marshaled below.
			if !json.Valid(input) || string(input) == "null" {
				input = json.RawMessage("{}")
			}

			blocks = append(blocks, anthropicContentBlock{
				Type:  "tool_use",
				ID:    common.SanitizeToolID(tc.ID),
				Name:  tc.Function.Name,
				Input: input,

				CacheControl: msg.BlockMark(i + 1).Control(),
			})
		}

		content, _ := json.Marshal(blocks)
		am.Content = content
		return am, nil
	}

	// Standard message: check for vision content first (handles both text + images),
	// then fall back to text-only, then pass-through.
	blocks, err := translateVisionContent(msg.Content)
	if err != nil {
		return anthropicMessage{}, err
	}
	if blocks != nil {
		content, _ := json.Marshal(blocks)
		am.Content = content
	} else if parts := extractTextParts(msg.Content); len(parts) > 0 {
		if blocks := textBlocksPreservingCacheControl(parts); len(blocks) > 0 {
			content, _ := json.Marshal(blocks)
			am.Content = content
		} else {
			am.Content = msg.Content
		}
	} else {
		// Content might already be structured — pass through as-is.
		am.Content = msg.Content
	}

	return am, nil
}

// translateVisionContent converts OpenAI vision content parts to Anthropic format.
// OpenAI: [{"type":"text","text":"..."}, {"type":"image_url","image_url":{"url":"data:image/png;base64,..."}}]
// OpenAI: [{"type":"file","file":{"file_id":"https://example.com/video.mp4","format":"video/mp4"}}]
// OpenAI: [{"type":"file","file":{"file_data":"data:application/pdf;base64,...","filename":"..."}}]
// Responses: [{"type":"file","file":{"file_url":"https://example.com/invoice.pdf"}}]
// Anthropic: [{"type":"text","text":"..."}, {"type":"image","source":{"type":"base64","media_type":"image/png","data":"..."}}]
//
//	[{"type":"document","source":{"type":"base64","media_type":"application/pdf","data":"..."}}]
//	[{"type":"document","source":{"type":"url","url":"https://example.com/invoice.pdf"}}]
//
// A file part whose file_data is an inline data: URI for a PDF or an image maps
// onto an Anthropic base64 document or image block (see inlineFileBlock), and one
// with an http(s) file_url onto a document block with that address. Any other
// file part keeps the file_id handling: an http(s) address is sent as one, and
// an id of the caller's OpenAI account, which Anthropic cannot read, is refused.
// An input_audio part has no form here: rejectInputAudio refuses it beforehand.
func translateVisionContent(content json.RawMessage) ([]anthropicContentBlock, error) {
	if len(content) == 0 {
		return nil, nil
	}

	var parts []struct {
		Type         string          `json:"type"`
		Text         string          `json:"text"`
		CacheControl json.RawMessage `json:"cache_control,omitempty"`
		ImageURL     *struct {
			URL    string `json:"url"`
			Detail string `json:"detail,omitempty"`
		} `json:"image_url"`
		File *struct {
			FileID   string `json:"file_id"`
			FileData string `json:"file_data"`
			FileURL  string `json:"file_url"`
			Format   string `json:"format"`
		} `json:"file"`
	}
	if err := json.Unmarshal(content, &parts); err != nil {
		return nil, nil
	}

	// Only process if we find multimodal content parts (image_url or file).
	hasMultimodal := false
	for _, p := range parts {
		if (p.Type == "image_url" && p.ImageURL != nil) ||
			(p.Type == "file" && p.File != nil) {
			hasMultimodal = true
			break
		}
	}
	if !hasMultimodal {
		return nil, nil
	}

	var blocks []anthropicContentBlock
	for _, p := range parts {
		cc := normalizeCacheControl(p.CacheControl)
		switch p.Type {
		case "text":
			blocks = append(blocks, anthropicContentBlock{Type: "text", Text: p.Text, CacheControl: cc})
		case "image_url":
			if p.ImageURL == nil {
				continue
			}
			block := convertImageToAnthropic(p.ImageURL.URL)
			if block != nil {
				block.CacheControl = cc
				blocks = append(blocks, *block)
			}
		case "file":
			if p.File == nil {
				continue
			}
			if block := inlineFileBlock(p.File.FileData, p.File.Format); block != nil {
				block.CacheControl = cc
				blocks = append(blocks, *block)
				continue
			}
			// A link is a document: https://platform.claude.com/docs/en/build-with-claude/pdf-support
			if link := models.FileLink(p.File.FileURL); link != "" {
				blocks = append(blocks, anthropicContentBlock{
					Type:         "document",
					Source:       &imageSource{Type: "url", URL: link},
					CacheControl: cc,
				})
				continue
			}
			if p.File.FileID == "" {
				continue
			}
			if models.FileLink(p.File.FileID) == "" { // names no provider: MiniMax gets this form, too
				return nil, models.ErrBadRequest("unsupported_content", "a file part with an OpenAI file_id cannot be forwarded to this provider; send file_data or file_url instead")
			}
			// file_id holds the URL; format holds the MIME type (e.g. "video/mp4").
			// Pass through as a URL-based source block.
			blocks = append(blocks, anthropicContentBlock{
				Type: "image", // Anthropic uses "image" type with source block for all binary data
				Source: &imageSource{
					Type: "url",
					URL:  p.File.FileID,
				},
				CacheControl: cc,
			})
		}
	}
	return blocks, nil
}

// rejectOpaqueFileIDs is the refusal of a file part in content that Anthropic cannot be
// sent, for a message of which only the text is sent: such a part must not go missing
// without a word.
func rejectOpaqueFileIDs(content json.RawMessage) error {
	_, err := translateVisionContent(content)
	return err
}

// rejectInputAudio is the refusal of a message with an input_audio part, which the
// Messages API has no place for, whatever the part holds. A tool result is not refused
// for one: MessagesFor leaves it out. Nothing was sent, so the refusal says nothing about
// the provider's health.
func rejectInputAudio(msg models.Message) error {
	if msg.Role == "tool" || !models.HasMedia(msg) {
		return nil
	}
	for _, part := range msg.ParsedContent().Parts {
		if part.Type == "input_audio" { // names no provider: MiniMax gets this form, too
			err := models.ErrBadRequest("unsupported_content", "input_audio content parts are not supported by this provider")
			err.NotSent = true
			return err
		}
	}
	return nil
}

// inlineFileBlock maps a file part's inline file_data onto an Anthropic base64
// source block: application/pdf becomes a document block and an image/* type
// an image block. The media type comes from the data: URI, then the part's
// format, then application/pdf. It returns nil when file_data is not a data:
// URI with data, or names another media type, so the part keeps the file_id
// handling.
func isValidBase64Data(data string) bool {
	if data == "" {
		return false
	}
	_, err := io.Copy(io.Discard, base64.NewDecoder(base64.StdEncoding, strings.NewReader(data)))
	return err == nil
}

func inlineFileBlock(fileData, format string) *anthropicContentBlock {
	if len(fileData) < 5 || !strings.EqualFold(fileData[:5], "data:") {
		return nil
	}
	mediaType, data := parseDataURI(fileData)
	if !isValidBase64Data(data) {
		return nil
	}
	mediaType = strings.ToLower(strings.TrimSpace(mediaType))
	if mediaType == "" {
		mediaType = strings.ToLower(strings.TrimSpace(format))
	}
	if mediaType == "" {
		mediaType = "application/pdf"
	}
	var blockType string
	switch mediaType {
	case "application/pdf":
		blockType = "document"
	case "image/png", "image/jpeg", "image/gif", "image/webp":
		blockType = "image"
	default:
		return nil
	}
	return &anthropicContentBlock{
		Type: blockType,
		Source: &imageSource{
			Type:      "base64",
			MediaType: mediaType,
			Data:      data,
		},
	}
}

// convertImageToAnthropic converts an image URL (data URI or HTTP URL) to Anthropic image block.
func convertImageToAnthropic(imageURL string) *anthropicContentBlock {
	// Handle data URIs: data:image/png;base64,iVBOR...
	if strings.HasPrefix(imageURL, "data:") {
		mediaType, data := parseDataURI(imageURL)
		if data == "" {
			return nil
		}
		return &anthropicContentBlock{
			Type: "image",
			Source: &imageSource{
				Type:      "base64",
				MediaType: mediaType,
				Data:      data,
			},
		}
	}

	// HTTP URLs: pass as URL type.
	return &anthropicContentBlock{
		Type: "image",
		Source: &imageSource{
			Type: "url",
			URL:  imageURL,
		},
	}
}

// parseDataURI extracts media type and base64 data from a data URI.
func parseDataURI(uri string) (mediaType, data string) {
	// data:image/png;base64,iVBOR...
	if len(uri) < 5 || !strings.EqualFold(uri[:5], "data:") {
		return "", ""
	}
	after := uri[5:]
	semicolonIdx := strings.Index(after, ";")
	if semicolonIdx < 0 {
		return "", ""
	}
	mediaType = after[:semicolonIdx]

	rest := after[semicolonIdx+1:]
	if len(rest) >= 7 && strings.EqualFold(rest[:7], "base64,") {
		data = rest[7:]
	}
	return mediaType, data
}

func translateToolChoice(raw json.RawMessage) (*anthropicToolChoice, error) {
	if string(raw) == "null" {
		return nil, nil
	}
	// Try as string first: "auto", "none", "required".
	var s string
	if err := json.Unmarshal(raw, &s); err == nil {
		switch s {
		case "auto":
			return &anthropicToolChoice{Type: "auto"}, nil
		case "none":
			// Tools stay declared so earlier tool_use turns remain valid.
			return &anthropicToolChoice{Type: "none"}, nil
		case "required":
			return &anthropicToolChoice{Type: "any"}, nil
		}
		// Constant text: the 400 must not reflect request content.
		return nil, fmt.Errorf("unsupported tool_choice mode")
	}

	// Try as object. OpenAI form: {"type":"function","function":{"name":"X"}}.
	// Anthropic-native forms: {"type":"auto"}, {"type":"none"}, {"type":"any"}, {"type":"tool","name":"X"}.
	var obj struct {
		Type                   string                `json:"type"`
		Name                   string                `json:"name"`
		DisableParallelToolUse models.ToolChoiceBool `json:"disable_parallel_tool_use"`
		Function               struct {
			Name string `json:"name"`
		} `json:"function"`
	}
	if err := json.Unmarshal(raw, &obj); err != nil {
		return nil, fmt.Errorf("unsupported tool_choice")
	}
	if obj.Name != "" && obj.Function.Name != "" && obj.Name != obj.Function.Name {
		return nil, fmt.Errorf("unsupported tool_choice")
	}
	switch obj.Type {
	case "function":
		if obj.Function.Name != "" {
			return &anthropicToolChoice{Type: "tool", Name: obj.Function.Name}, nil
		}
		if obj.Name != "" {
			return &anthropicToolChoice{Type: "tool", Name: obj.Name}, nil
		}
	case "tool":
		if obj.Name != "" {
			return &anthropicToolChoice{Type: "tool", Name: obj.Name, DisableParallelToolUse: bool(obj.DisableParallelToolUse)}, nil
		}
	case "auto":
		return &anthropicToolChoice{Type: "auto", DisableParallelToolUse: bool(obj.DisableParallelToolUse)}, nil
	case "none":
		return &anthropicToolChoice{Type: "none"}, nil
	case "any":
		return &anthropicToolChoice{Type: "any", DisableParallelToolUse: bool(obj.DisableParallelToolUse)}, nil
	}

	return nil, fmt.Errorf("unsupported tool_choice")
}

func translateResponse(resp *anthropicResponse) *models.ChatCompletionResponse {
	msg := models.Message{
		Role: "assistant",
	}

	var textParts []string
	var toolCalls []models.ToolCall
	var hasMultipart bool // true if response contains image blocks

	// Collect thinking blocks for the canonical ThinkingBlocks field.
	type thinkingBlock struct {
		Type      string `json:"type"`
		Thinking  string `json:"thinking,omitempty"`
		Signature string `json:"signature,omitempty"`
	}
	var thinkingBlocks []thinkingBlock

	// Citations arrive attached to the text block they support. The canonical
	// message carries one flat annotation list over the joined text, so track
	// where each block lands in that string to give every annotation a span.
	var annotations []urlCitation
	textLen := 0

	for _, block := range resp.Content {
		switch block.Type {
		case "text":
			textParts = append(textParts, block.Text)
			annotations = append(annotations, citationsForBlock(block, textLen)...)
			textLen += len(block.Text)
		case "thinking":
			// Anthropic extended thinking blocks (Claude 3.7+).
			// Stash on the canonical message so the inbound translator can
			// promote them back to Anthropic thinking content blocks on the
			// response path.
			if block.Thinking != "" {
				thinkingBlocks = append(thinkingBlocks, thinkingBlock{
					Type:     "thinking",
					Thinking: block.Thinking,
				})
			}
		case "tool_use":
			args, _ := json.Marshal(block.Input)
			toolCalls = append(toolCalls, models.ToolCall{
				ID:   block.ID,
				Type: "function",
				Function: models.FunctionCall{
					Name:      block.Name,
					Arguments: string(args),
				},
			})
		case "image":
			hasMultipart = true
		}
	}

	if len(toolCalls) > 0 {
		msg.ToolCalls = toolCalls
	}

	// Serialize thinking blocks onto the canonical message field so the inbound
	// translation layer can promote them back to Anthropic thinking blocks.
	if len(thinkingBlocks) > 0 {
		if b, err := json.Marshal(thinkingBlocks); err == nil {
			msg.ThinkingBlocks = b
		}
	}

	if len(annotations) > 0 {
		if b, err := json.Marshal(annotations); err == nil {
			msg.Annotations = b
		}
	}

	// If the response contains image blocks, use OpenAI multipart content format
	// so that both text and images are preserved.
	if hasMultipart {
		var parts []json.RawMessage
		for _, block := range resp.Content {
			switch block.Type {
			case "text":
				part, _ := json.Marshal(map[string]string{"type": "text", "text": block.Text})
				parts = append(parts, part)
			case "thinking":
				if block.Thinking != "" {
					part, _ := json.Marshal(map[string]string{
						"type": "text",
						"text": "<thinking>\n" + block.Thinking + "\n</thinking>",
					})
					parts = append(parts, part)
				}
			case "image":
				if block.Source != nil {
					var dataURL string
					if block.Source.Type == "base64" && block.Source.Data != "" {
						mediaType := block.Source.MediaType
						if mediaType == "" {
							mediaType = "image/png"
						}
						dataURL = "data:" + mediaType + ";base64," + block.Source.Data
					} else if block.Source.URL != "" {
						dataURL = block.Source.URL
					}
					if dataURL != "" {
						part, _ := json.Marshal(map[string]interface{}{
							"type": "image_url",
							"image_url": map[string]string{
								"url": dataURL,
							},
						})
						parts = append(parts, part)
					}
				}
			}
		}
		if len(parts) > 0 {
			content, _ := json.Marshal(parts)
			msg.Content = content
		}
	} else if len(textParts) > 0 {
		// Simple string format for backward compatibility.
		combined := strings.Join(textParts, "")
		msg.Content = json.RawMessage(mustMarshal(combined))
	}

	return &models.ChatCompletionResponse{
		ID:      resp.ID,
		Object:  "chat.completion",
		Created: time.Now().Unix(),
		Model:   resp.Model,
		Choices: []models.Choice{
			{
				Index:        0,
				Message:      msg,
				FinishReason: mapStopReason(resp.StopReason),
			},
		},
		Usage:        resp.Usage.toUsage(),
		SchemaMissed: resp.StopReason == schemaMissed,
		CallsWhole:   len(toolCalls) > 0 && resp.Content[len(resp.Content)-1].Type != "tool_use",
	}
}

// urlCitation is OpenAI's annotation shape, which its own web-search responses
// use, so a caller already handling those needs no gateway-specific parsing.
type urlCitation struct {
	Type        string          `json:"type"`
	URLCitation urlCitationBody `json:"url_citation"`
}

type urlCitationBody struct {
	StartIndex int    `json:"start_index"`
	EndIndex   int    `json:"end_index"`
	URL        string `json:"url"`
	Title      string `json:"title,omitempty"`
	CitedText  string `json:"cited_text,omitempty"`
}

// citationsForBlock maps one text block's citations onto the joined response
// text. Anthropic cites a whole block rather than a character range, so the
// span is the block's own extent — offset is where it starts in the join.
func citationsForBlock(block anthropicContentBlock, offset int) []urlCitation {
	if len(block.Citations) == 0 {
		return nil
	}
	var cites []anthropicCitation
	if err := json.Unmarshal(block.Citations, &cites); err != nil {
		slog.Warn("anthropic: could not decode citations, dropping them",
			models.ErrorTypeAttr(err))
		return nil
	}
	out := make([]urlCitation, 0, len(cites))
	for _, c := range cites {
		if c.URL == "" {
			continue
		}
		out = append(out, urlCitation{
			Type: "url_citation",
			URLCitation: urlCitationBody{
				StartIndex: offset,
				EndIndex:   offset + len(block.Text),
				URL:        c.URL,
				Title:      c.Title,
				CitedText:  c.CitedText,
			},
		})
	}
	if len(out) == 0 {
		return nil
	}
	return out
}

func serverToolUsage(u *anthropicServerTool) *models.ServerToolUsage {
	if u == nil || u.WebSearchRequests == 0 {
		return nil
	}
	return &models.ServerToolUsage{WebSearchRequests: u.WebSearchRequests}
}

// schemaMissed ends an answer that never matched the schema it was asked for. Its JSON can
// be cut short or absent, and the same request can succeed.
// https://platform.claude.com/docs/en/build-with-claude/structured-outputs/output-that-never-matches
const schemaMissed = "schema_enforcement_failed"

func mapStopReason(reason string) string {
	switch reason {
	case "end_turn":
		return "stop"
	case "max_tokens":
		return "length"
	case "stop_sequence":
		return "stop"
	case "tool_use":
		return "tool_calls"
	case "pause_turn":
		// A long-running server tool turn that Anthropic paused and expects to
		// be handed back. It is not finished, so do not report "stop" — the
		// nearest honest OpenAI reason is a truncated generation.
		return "length"
	case "model_context_window_exceeded":
		return "length"
	case schemaMissed: // Anthropic's own API for OpenAI's clients says "length" too
		return "length"
	case "refusal":
		return "content_filter"
	default:
		return "stop"
	}
}

func parseAnthropicError(status int, body []byte, secrets ...string) *models.APIError {
	var errResp anthropicErrorResponse
	if err := json.Unmarshal(body, &errResp); err == nil && errResp.Error.Message != "" {
		// An answer with no error type (an OpenAI-shaped body, say) is
		// coded by its HTTP status: "provider_" alone names nothing.
		code := "provider_" + common.RedactProviderText(errResp.Error.Type, secrets...)
		if errResp.Error.Type == "" {
			code = fmt.Sprintf("provider_%d", status)
		}
		codeExtra := strings.Contains(strings.ToLower(errResp.Error.Message), "extra usage") && status == http.StatusBadRequest
		if codeExtra {
			code = "anthropic_oauth_extra_usage_required"
		}
		return &models.APIError{
			Status:         mapAnthropicStatus(status, errResp.Error.Type),
			Type:           mapAnthropicErrorType(errResp.Error.Type),
			Code:           code,
			Message:        common.RedactProviderText(errResp.Error.Message, secrets...),
			ProviderStatus: status,
			DetailCode: func() string {
				if codeExtra {
					return "anthropic_oauth_extra_usage_required"
				}
				return anthropicfmt.DetailCode(body)
			}(),
		}
	}

	// Redact before the cut: a cut inside a URL or token can leave part of a
	// credential that no longer reads as one.
	msg := common.ErrorExcerpt(body, common.DefaultErrorExcerptLength, secrets...)
	e := models.ErrUpstreamProvider(status, fmt.Sprintf("anthropic error (HTTP %d): %s", status, msg))
	e.ProviderStatus = status // A real HTTP refusal, not a synthetic gateway failure.
	return e
}

func mapAnthropicStatus(httpStatus int, errorType string) int {
	switch errorType {
	case "invalid_request_error":
		return http.StatusBadRequest
	case "authentication_error":
		return http.StatusUnauthorized
	case "permission_error":
		return http.StatusForbidden
	case "not_found_error":
		return http.StatusNotFound
	case "rate_limit_error":
		return http.StatusTooManyRequests
	case "overloaded_error":
		return http.StatusBadGateway
	default:
		if httpStatus >= 400 {
			return http.StatusBadGateway
		}
		return http.StatusBadGateway
	}
}

func mapAnthropicErrorType(errorType string) string {
	switch errorType {
	case "invalid_request_error":
		return models.ErrTypeInvalidRequest
	case "authentication_error":
		return models.ErrTypeAuthentication
	case "permission_error":
		return models.ErrTypePermission
	case "not_found_error":
		return models.ErrTypeNotFound
	case "rate_limit_error":
		return models.ErrTypeRateLimit
	default:
		return models.ErrTypeUpstream
	}
}

// --- Helpers ---

type textContentPart struct {
	Text         string
	CacheControl json.RawMessage
}

func normalizeCacheControl(raw json.RawMessage) json.RawMessage {
	trimmed := strings.TrimSpace(string(raw))
	if trimmed == "" || trimmed == "null" {
		return nil
	}
	return json.RawMessage(trimmed)
}

func extractTextParts(content json.RawMessage) []textContentPart {
	if len(content) == 0 {
		return nil
	}
	var s string
	if err := json.Unmarshal(content, &s); err == nil {
		if s == "" {
			return nil
		}
		return []textContentPart{{Text: s}}
	}
	var parts []struct {
		Type         string          `json:"type"`
		Text         string          `json:"text"`
		CacheControl json.RawMessage `json:"cache_control,omitempty"`
	}
	if err := json.Unmarshal(content, &parts); err == nil {
		var out []textContentPart
		for _, p := range parts {
			if p.Type == "text" {
				cc := normalizeCacheControl(p.CacheControl)
				if p.Text == "" && len(cc) == 0 {
					continue
				}
				out = append(out, textContentPart{Text: p.Text, CacheControl: cc})
			}
		}
		return out
	}
	return nil
}

func joinTextParts(parts []textContentPart) string {
	if len(parts) == 0 {
		return ""
	}
	texts := make([]string, len(parts))
	for i, p := range parts {
		texts[i] = p.Text
	}
	return strings.Join(texts, "")
}

func textBlocksPreservingCacheControl(parts []textContentPart) []anthropicContentBlock {
	hasCacheControl := false
	for _, p := range parts {
		if len(p.CacheControl) > 0 {
			hasCacheControl = true
			break
		}
	}
	if !hasCacheControl {
		joined := joinTextParts(parts)
		if joined == "" {
			return nil
		}
		return []anthropicContentBlock{{Type: "text", Text: joined}}
	}
	blocks := make([]anthropicContentBlock, 0, len(parts))
	for _, p := range parts {
		blocks = append(blocks, anthropicContentBlock{
			Type:         "text",
			Text:         p.Text,
			CacheControl: p.CacheControl,
		})
	}
	return blocks
}

func extractTextContent(content json.RawMessage) string {
	if len(content) == 0 {
		return ""
	}
	var s string
	if err := json.Unmarshal(content, &s); err == nil {
		return s
	}
	return joinTextParts(extractTextParts(content))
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
