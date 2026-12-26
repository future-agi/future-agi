package bedrock

import (
	"encoding/base64"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net"
	"net/http"
	"regexp"
	"slices"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/netguard"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

// sharedDownloadClient is a package-level HTTP client with connection pooling
// for downloading images and files from external URLs.
var sharedDownloadClient = &http.Client{
	Timeout: 30 * time.Second,
	Transport: &http.Transport{
		MaxIdleConns:        20,
		MaxIdleConnsPerHost: 5,
		IdleConnTimeout:     90 * time.Second,
		// SSRF protection at connect time: a request's URL must not reach
		// private, loopback, link-local or cloud metadata addresses.
		DialContext: netguard.DialContext(net.Dialer{Timeout: 10 * time.Second}, false),
	},
}

// Bedrock uses Anthropic Messages format for Claude models.
// These types mirror the Anthropic format used by Bedrock's Messages API.

type bedrockRequest struct {
	AnthropicVersion string                `json:"anthropic_version"`
	Model            string                `json:"-"` // Used in URL path, not body.
	Messages         []bedrockMessage      `json:"messages"`
	System           string                `json:"system,omitempty"`
	SystemBlocks     []bedrockContentBlock `json:"-"` // the system text when a part of it has a cache mark
	MaxTokens        int                   `json:"max_tokens"`
	Temperature      *float64              `json:"temperature,omitempty"`
	TopP             *float64              `json:"top_p,omitempty"`
	StopSequences    []string              `json:"stop_sequences,omitempty"`
	Stream           bool                  `json:"-"` // Determined by endpoint, not body field.
	Tools            []bedrockTool         `json:"tools,omitempty"`
	ToolChoice       *bedrockToolChoice    `json:"tool_choice,omitempty"`
	OutputConfig     *bedrockOutputConfig  `json:"output_config,omitempty"`

	leftOut []string // of its messages
}

// MarshalJSON writes the system text as blocks when one of them has a cache mark.
func (r bedrockRequest) MarshalJSON() ([]byte, error) {
	type plain bedrockRequest
	if len(r.SystemBlocks) == 0 {
		return json.Marshal(plain(r))
	}
	return json.Marshal(struct {
		plain
		System []bedrockContentBlock `json:"system"`
	}{plain(r), r.SystemBlocks})
}

type bedrockOutputConfig struct {
	Effort string               `json:"effort,omitempty"`
	Format *bedrockOutputFormat `json:"format,omitempty"`
}

type bedrockOutputFormat struct {
	Type   string          `json:"type"`
	Schema json.RawMessage `json:"schema,omitempty"`
}

type bedrockMessage struct {
	Role    string          `json:"role"`
	Content json.RawMessage `json:"content"`

	leftOut []string // the kinds of parts that could not be sent (models.LeaveOut)
}

// messageContentHasToolResult reports whether the Content RawMessage decodes
// to a block array containing at least one tool_result block. Used to scope
// same-role merging to tool-result sequences only.
func messageContentHasToolResult(content json.RawMessage) bool {
	if len(content) == 0 {
		return false
	}
	var blocks []bedrockContentBlock
	if err := json.Unmarshal(content, &blocks); err != nil {
		return false
	}
	for _, b := range blocks {
		if b.Type == "tool_result" {
			return true
		}
	}
	return false
}

// encodeBlocks is content, a JSON list of content blocks, encoded anew.
func encodeBlocks(content json.RawMessage) (json.RawMessage, error) {
	blocks := []bedrockContentBlock{}
	if err := json.Unmarshal(content, &blocks); err != nil || blocks == nil {
		return json.RawMessage("[]"), err
	}
	return json.Marshal(blocks)
}

type bedrockContentBlock struct {
	Type      string          `json:"type"`
	Text      string          `json:"text,omitempty"`
	ID        string          `json:"id,omitempty"`
	Name      string          `json:"name,omitempty"`
	Input     json.RawMessage `json:"input,omitempty"`
	ToolUseID string          `json:"tool_use_id,omitempty"`
	Content   json.RawMessage `json:"content,omitempty"`
	IsError   bool            `json:"is_error,omitempty"`
	Source    *imageSource    `json:"source,omitempty"`

	CacheControl json.RawMessage `json:"cache_control,omitempty"`
}

type imageSource struct {
	Type      string `json:"type"`
	MediaType string `json:"media_type,omitempty"`
	Data      string `json:"data,omitempty"`
	URL       string `json:"url,omitempty"`
}

type bedrockTool struct {
	Name        string          `json:"name"`
	Description string          `json:"description,omitempty"`
	InputSchema json.RawMessage `json:"input_schema"`
	Strict      *bool           `json:"strict,omitempty"`

	CacheControl json.RawMessage `json:"cache_control,omitempty"`
}

type bedrockToolChoice struct {
	Type                   string `json:"type"`
	Name                   string `json:"name,omitempty"`
	DisableParallelToolUse bool   `json:"disable_parallel_tool_use,omitempty"`
}

type bedrockResponse struct {
	ID         string                `json:"id"`
	Type       string                `json:"type"`
	Model      string                `json:"model"`
	Role       string                `json:"role"`
	Content    []bedrockContentBlock `json:"content"`
	StopReason string                `json:"stop_reason"`
	Usage      *bedrockUsage         `json:"usage"`
}

// bedrockUsage is the Anthropic usage block Bedrock returns for Claude.
// InputTokens counts only the input after the last cache breakpoint; the
// cache reads and writes are counted apart.
type bedrockUsage struct {
	InputTokens              *int `json:"input_tokens"`
	CacheReadInputTokens     int  `json:"cache_read_input_tokens,omitempty"`
	CacheCreationInputTokens int  `json:"cache_creation_input_tokens,omitempty"`
	// CacheCreation splits the cache writes by lifetime: one of an hour costs more.
	// It is read apart, so a malformed split does not fail the answer.
	CacheCreation json.RawMessage `json:"cache_creation,omitempty"`
	OutputTokens  *int            `json:"output_tokens"`
}

// toUsage maps the usage to the OpenAI shape: prompt tokens count every
// input token, cache reads and writes included, and the reads and writes go
// in prompt_tokens_details as cached_tokens and cache_write_tokens.
func (u *bedrockUsage) toUsage() *models.Usage {
	if u == nil {
		return nil
	}
	prompt := models.AddTokenCount(u.InputTokens, u.CacheReadInputTokens+u.CacheCreationInputTokens)
	usage := models.NewUsage(prompt, u.OutputTokens)
	usage.PromptDetails.CachedTokens = u.CacheReadInputTokens
	usage.PromptDetails.CacheWriteTokens = u.CacheCreationInputTokens
	if json.Unmarshal(u.CacheCreation, &usage.CacheCreation) != nil {
		usage.CacheCreation = nil // the writes are priced as those of five minutes
	}
	usage.MergeDetails()
	return usage
}

// --- Translation functions ---

func translateRequest(req *models.ChatCompletionRequest) (*bedrockRequest, string) {
	modelID := askedModelID(req.Model)

	br := &bedrockRequest{
		AnthropicVersion: "bedrock-2023-05-31",
		Model:            modelID,
		Temperature:      req.Temperature,
		TopP:             req.TopP,
	}

	// Set max_tokens.
	switch {
	case req.MaxTokens != nil:
		br.MaxTokens = *req.MaxTokens
	case req.MaxCompletionTokens != nil:
		br.MaxTokens = *req.MaxCompletionTokens
	default:
		br.MaxTokens = 4096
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
		br.StopSequences = stops
	}

	// Extract system messages and convert remaining messages.
	var systemParts []string
	var systemBlocks []bedrockContentBlock
	merged := false // the last message holds several, and its Content is ours to extend
	messages := models.MessagesFor(models.RouteBedrock, req)
	for _, msg := range messages {
		if msg.Role == "system" {
			text := extractTextContent(msg.Content)
			if text != "" {
				systemParts = append(systemParts, text)
				systemBlocks = append(systemBlocks, textBlocks(msg.Content)...)
			}
			continue
		}

		bm := translateMessage(msg)
		br.leftOut = append(br.leftOut, bm.leftOut...)
		// Bedrock requires alternating user/assistant roles. Merge consecutive
		// same-role messages ONLY when BOTH sides are tool results — that's
		// the only case the API forces us to collapse (multiple OpenAI "tool"
		// messages all map to the same role with tool_result blocks). We
		// deliberately don't bundle plain user/user or assistant/assistant
		// turns, nor a real user follow-up into a prior tool result: those
		// silently rewrite caller intent. Bedrock will surface a clear
		// alternation error in those cases.
		last := len(br.Messages) - 1
		shouldMerge := last >= 0 &&
			bm.Role == br.Messages[last].Role &&
			msg.Role == "tool" &&
			(merged || messageContentHasToolResult(br.Messages[last].Content))
		if !shouldMerge {
			br.Messages, merged = append(br.Messages, bm), false
			continue
		}
		existing, errExisting := br.Messages[last].Content, error(nil)
		if !merged {
			existing, errExisting = encodeBlocks(existing)
		}
		additional, errAdditional := encodeBlocks(bm.Content)
		if errExisting != nil || errAdditional != nil {
			// If either side's Content can't be parsed as a content-block
			// array (e.g. legacy pass-through where Content is a JSON
			// string), fall back to appending separately. A clear Bedrock
			// alternation error beats silently dropping content via a
			// botched merge.
			slog.Warn("bedrock: same-role merge skipped — content not a block array",
				"role", bm.Role,
				"existing_err", errExisting,
				"additional_err", errAdditional)
			br.Messages, merged = append(br.Messages, bm), false
			continue
		}
		if len(additional) > len("[]") {
			existing = append(append(existing[:len(existing)-1], ','), additional[1:]...)
		}
		br.Messages[last].Content, merged = existing, true
	}

	if slices.ContainsFunc(systemBlocks, func(b bedrockContentBlock) bool { return b.CacheControl != nil }) {
		br.SystemBlocks = systemBlocks
	} else if len(systemParts) > 0 {
		br.System = strings.Join(systemParts, "\n\n")
	}

	// Translate tools.
	if len(req.Tools) > 0 {
		for _, t := range req.Tools {
			if t.Type != "function" {
				continue
			}
			br.Tools = append(br.Tools, bedrockTool{
				Name:        t.Function.Name,
				Description: t.Function.Description,
				InputSchema: t.Function.Parameters,
				Strict:      t.Function.Strict,
			})
			br.Tools[len(br.Tools)-1].CacheControl = models.BedrockToolMark(req, t)
		}
	}

	// Translate tool_choice.
	if len(req.ToolChoice) > 0 {
		tc := translateToolChoice(req.ToolChoice)
		if tc != nil {
			br.ToolChoice = tc
		}
	}

	if req.ParallelToolCalls != nil && !*req.ParallelToolCalls && len(br.Tools) > 0 {
		// A tool_choice of none is not sent, and it must not be turned into auto
		// here just to carry the parallel setting.
		choiceMode, _, _ := classifyToolChoice(req.ToolChoice)
		if choiceMode != "none" && (br.ToolChoice == nil || br.ToolChoice.Type != "none") {
			if br.ToolChoice == nil {
				br.ToolChoice = &bedrockToolChoice{Type: "auto"}
			}
			br.ToolChoice.DisableParallelToolUse = true
		}
	}

	if schema := extractResponseFormatSchema(req.ResponseFormat); len(schema) > 0 {
		br.OutputConfig = &bedrockOutputConfig{
			Format: &bedrockOutputFormat{
				Type:   "json_schema",
				Schema: schema,
			},
		}
	}
	if effort := models.BedrockClaudeEffort(req); effort != "" {
		if br.OutputConfig == nil {
			br.OutputConfig = &bedrockOutputConfig{}
		}
		br.OutputConfig.Effort = effort
	}

	return br, modelID
}

func extractResponseFormatSchema(rf *models.ResponseFormat) json.RawMessage {
	if rf == nil || rf.Type != "json_schema" || len(rf.JSONSchema) == 0 {
		return nil
	}
	var wrapper struct {
		Schema json.RawMessage `json:"schema"`
	}
	if json.Unmarshal(rf.JSONSchema, &wrapper) == nil && len(wrapper.Schema) > 0 {
		return wrapper.Schema
	}
	return rf.JSONSchema
}

func translateMessage(msg models.Message) bedrockMessage {
	bm := bedrockMessage{
		Role: msg.Role,
	}

	// Handle tool result messages. The Messages API accepts only the user and
	// assistant roles, so a tool result travels as a user message.
	if msg.Role == "tool" {
		bm.Role = "user"
		block := bedrockContentBlock{
			Type:         "tool_result",
			ToolUseID:    msg.ToolCallID,
			CacheControl: msg.BlockMark(0).Control(),
		}
		blocks, leftOut := mediaBlocks(msg.Content)
		bm.leftOut = leftOut
		blocks = slices.DeleteFunc(blocks, func(b bedrockContentBlock) bool { return b.Type == "text" && b.Text == "" })
		if len(blocks) == 0 {
			blocks = textBlocks(msg.Content)
		}
		if msg.IsError {
			// A result with is_error has to have content, and text only.
			media := slices.ContainsFunc(blocks, func(b bedrockContentBlock) bool { return b.Type != "text" })
			if media || len(blocks) == 0 {
				blocks = slices.Insert(blocks, 0, bedrockContentBlock{Type: "text", Text: "The tool reported an error."})
			}
			block.IsError = !media
		}
		if len(blocks) > 0 {
			block.Content, _ = json.Marshal(blocks)
		}
		content, _ := json.Marshal([]bedrockContentBlock{block})
		bm.Content = content
		return bm
	}

	// Handle assistant messages with tool calls.
	if msg.Role == "assistant" && len(msg.ToolCalls) > 0 {
		var blocks []bedrockContentBlock
		blocks = append(blocks, textBlocks(msg.Content)...)
		for i, tc := range msg.ToolCalls {
			input := json.RawMessage(strings.TrimSpace(tc.Function.Arguments))
			if !json.Valid(input) || string(input) == "null" {
				input = json.RawMessage("{}")
			}
			blocks = append(blocks, bedrockContentBlock{
				Type:  "tool_use",
				ID:    tc.ID,
				Name:  tc.Function.Name,
				Input: input,

				CacheControl: msg.BlockMark(i + 1).Control(),
			})
		}
		content, _ := json.Marshal(blocks)
		bm.Content = content
		return bm
	}

	// Standard message: check vision content first (handles both text + images),
	// then fall back to text-only, then pass-through.
	blocks, leftOut := mediaBlocks(msg.Content)
	bm.leftOut = leftOut
	if blocks != nil {
		content, _ := json.Marshal(blocks)
		bm.Content = content
	} else if blocks := textBlocks(msg.Content); len(blocks) > 0 {
		content, _ := json.Marshal(blocks)
		bm.Content = content
	} else {
		bm.Content = msg.Content
	}

	return bm
}

func translateVisionContent(content json.RawMessage) []bedrockContentBlock {
	blocks, _ := mediaBlocks(content)
	return blocks
}

// mediaBlocks converts OpenAI vision content parts to Bedrock (Anthropic) format.
// Handles image_url, input_audio, and file content part types. leftOut names the
// pictures and files among them that could not be read or loaded.
func mediaBlocks(content json.RawMessage) (blocks []bedrockContentBlock, leftOut []string) {
	if len(content) == 0 {
		return nil, nil
	}

	var parts []struct {
		Type         string          `json:"type"`
		Text         string          `json:"text"`
		CacheControl json.RawMessage `json:"cache_control"`
		ImageURL     *struct {
			URL string `json:"url"`
		} `json:"image_url"`
		InputAudio *struct {
			Data   string `json:"data"`
			Format string `json:"format"`
		} `json:"input_audio"`
		File *struct {
			FileID string `json:"file_id"`
			Format string `json:"format"`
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

	for _, p := range parts {
		before := len(blocks)
		switch p.Type {
		case "text":
			blocks = append(blocks, bedrockContentBlock{Type: "text", Text: p.Text})
		case "image_url":
			if p.ImageURL == nil {
				continue
			}
			block := convertImageToBedrock(p.ImageURL.URL)
			if block != nil {
				blocks = append(blocks, *block)
			} else {
				leftOut = append(leftOut, "image")
			}
		case "input_audio":
			// Bedrock Claude does not support audio input — skip and warn rather
			// than sending audio as type:"image" which will always fail.
			if p.InputAudio != nil {
				slog.Warn("bedrock: input_audio content type not supported, skipping part",
					"format", p.InputAudio.Format)
			}
			continue
		case "file":
			if p.File == nil || p.File.FileID == "" {
				leftOut = append(leftOut, "file")
				continue
			}
			// file_id holds the URL; format holds the MIME type (e.g. "video/mp4").
			// Bedrock only supports base64-encoded data, so download and encode.
			mediaType, data, err := downloadImageAsBase64(p.File.FileID)
			if err != nil {
				leftOut = append(leftOut, "file")
				continue
			}
			// Prefer the format from the content part if provided.
			if p.File.Format != "" {
				mediaType = p.File.Format
			}
			blocks = append(blocks, bedrockContentBlock{
				Type: "image", // Bedrock uses "image" type with source block for all binary data
				Source: &imageSource{
					Type:      "base64",
					MediaType: mediaType,
					Data:      data,
				},
			})
		}
		if len(blocks) > before {
			blocks[before].CacheControl = cacheControl(p.CacheControl)
		}
	}
	return blocks, leftOut
}

// cacheControl is the mark on a part of a content, nil for none. MessagesFor puts it
// there, and takes it away where the model has none.
func cacheControl(raw json.RawMessage) json.RawMessage {
	if len(raw) == 0 || string(raw) == "null" {
		return nil
	}
	return raw
}

// textBlocks is the text of a content: one block for each part when one of them has a
// cache mark, else one for all, or none for an empty one.
func textBlocks(content json.RawMessage) []bedrockContentBlock {
	var parts []struct {
		Type         string          `json:"type"`
		Text         string          `json:"text"`
		CacheControl json.RawMessage `json:"cache_control"`
	}
	var blocks []bedrockContentBlock
	marked := false
	if json.Unmarshal(content, &parts) == nil {
		for _, p := range parts {
			if p.Type != "text" || p.Text == "" {
				continue // an empty one is refused, also without a mark
			}
			mark := cacheControl(p.CacheControl)
			marked = marked || mark != nil
			blocks = append(blocks, bedrockContentBlock{Type: "text", Text: p.Text, CacheControl: mark})
		}
	}
	if marked {
		return blocks
	}
	if text := extractTextContent(content); text != "" {
		return []bedrockContentBlock{{Type: "text", Text: text}}
	}
	return nil
}

func convertImageToBedrock(imageURL string) *bedrockContentBlock {
	if strings.HasPrefix(imageURL, "data:") {
		mediaType, data := parseDataURI(imageURL)
		if data == "" {
			return nil
		}
		return &bedrockContentBlock{
			Type: "image",
			Source: &imageSource{
				Type:      "base64",
				MediaType: mediaType,
				Data:      data,
			},
		}
	}

	// Bedrock Claude only supports base64-encoded images, not URL references.
	// Download the image and convert to base64.
	if strings.HasPrefix(imageURL, "http://") || strings.HasPrefix(imageURL, "https://") {
		mediaType, data, err := downloadImageAsBase64(imageURL)
		if err != nil {
			return nil
		}
		return &bedrockContentBlock{
			Type: "image",
			Source: &imageSource{
				Type:      "base64",
				MediaType: mediaType,
				Data:      data,
			},
		}
	}

	return nil
}

// downloadImageAsBase64 fetches an image from a URL and returns it as base64-encoded data.
// The function uses a shared HTTP client with SSRF protection that rejects private/reserved IPs.
func downloadImageAsBase64(rawURL string) (mediaType, data string, err error) {
	resp, err := sharedDownloadClient.Get(rawURL)
	if err != nil {
		return "", "", fmt.Errorf("downloading image: %w", err)
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return "", "", fmt.Errorf("downloading image: HTTP %d", resp.StatusCode)
	}

	// Limit to 20MB to prevent abuse.
	body, err := io.ReadAll(io.LimitReader(resp.Body, 20*1024*1024))
	if err != nil {
		return "", "", fmt.Errorf("reading image body: %w", err)
	}

	// Determine media type from Content-Type header, falling back to detection from URL.
	contentType := resp.Header.Get("Content-Type")
	if contentType != "" {
		// Strip parameters like "; charset=utf-8".
		if idx := strings.Index(contentType, ";"); idx >= 0 {
			contentType = strings.TrimSpace(contentType[:idx])
		}
		mediaType = contentType
	} else {
		mediaType = inferMediaType(rawURL)
	}

	data = base64.StdEncoding.EncodeToString(body)
	return mediaType, data, nil
}

// inferMediaType guesses the media type from a URL's file extension.
func inferMediaType(url string) string {
	lower := strings.ToLower(url)
	switch {
	case strings.HasSuffix(lower, ".png"):
		return "image/png"
	case strings.HasSuffix(lower, ".gif"):
		return "image/gif"
	case strings.HasSuffix(lower, ".webp"):
		return "image/webp"
	default:
		return "image/jpeg"
	}
}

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

// classifyToolChoice reads a tool_choice value and returns its mode ("auto",
// "none", "required", "function" or "allowed_tools") and, for "function", the
// function name.
func classifyToolChoice(raw json.RawMessage) (mode, name string, err error) {
	if len(raw) == 0 || string(raw) == "null" {
		return "", "", nil
	}
	var s string
	if json.Unmarshal(raw, &s) == nil {
		switch s {
		case "auto", "none", "required":
			return s, "", nil
		}
		return "", "", fmt.Errorf("unsupported tool_choice mode")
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
		return "", "", fmt.Errorf("unsupported tool_choice")
	}
	if obj.Name != "" && obj.Function.Name != "" && obj.Name != obj.Function.Name {
		return "", "", fmt.Errorf("unsupported tool_choice")
	}
	switch obj.Type {
	case "function":
		if obj.Function.Name != "" {
			return "function", obj.Function.Name, nil
		}
		if obj.Name != "" {
			return "function", obj.Name, nil
		}
	case "tool":
		if obj.Name != "" {
			return "function", obj.Name, nil
		}
	case "auto":
		return "auto", "", nil
	case "none":
		return "none", "", nil
	case "any":
		return "required", "", nil
	case "allowed_tools":
		return "allowed_tools", "", nil
	}
	return "", "", fmt.Errorf("unsupported tool_choice")
}

func nativeDisablesParallel(raw json.RawMessage) bool {
	var obj struct {
		Type                   string `json:"type"`
		DisableParallelToolUse bool   `json:"disable_parallel_tool_use"`
	}
	if json.Unmarshal(raw, &obj) != nil || !obj.DisableParallelToolUse {
		return false
	}
	switch obj.Type {
	case "auto", "any", "tool":
		return true
	}
	return false
}

func normalizeToolChoice(req *models.ChatCompletionRequest) (*models.ChatCompletionRequest, error) {
	mode, name, err := classifyToolChoice(req.ToolChoice)
	if err != nil {
		return nil, models.ErrToolRefusal("invalid_tool_choice", err.Error())
	}
	var canonical json.RawMessage
	switch mode {
	case "", "allowed_tools":
		return req, nil
	case "function":
		canonical, err = json.Marshal(map[string]any{"type": "function", "function": map[string]string{"name": name}})
	default:
		canonical, err = json.Marshal(mode)
	}
	if err != nil {
		return nil, models.ErrInternal(fmt.Sprintf("bedrock: encoding tool_choice: %v", err))
	}
	disableParallel := nativeDisablesParallel(req.ToolChoice)
	if string(canonical) == string(req.ToolChoice) && !disableParallel {
		return req, nil
	}
	out := *req
	out.ToolChoice = canonical
	if disableParallel {
		falseValue := false
		out.ParallelToolCalls = &falseValue
	}
	return &out, nil
}

func translateToolChoice(raw json.RawMessage) *bedrockToolChoice {
	mode, name, err := classifyToolChoice(raw)
	if err != nil {
		return nil
	}
	switch mode {
	case "auto":
		return &bedrockToolChoice{Type: "auto"}
	case "required":
		return &bedrockToolChoice{Type: "any"}
	case "function":
		return &bedrockToolChoice{Type: "tool", Name: name}
	}
	return nil
}

func translateResponse(resp *bedrockResponse) *models.ChatCompletionResponse {
	msg := models.Message{
		Role: "assistant",
	}

	var textParts []string
	var toolCalls []models.ToolCall
	var hasMultipart bool // true if response contains image blocks

	for _, block := range resp.Content {
		switch block.Type {
		case "text":
			textParts = append(textParts, block.Text)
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

	// If the response contains image blocks, use OpenAI multipart content format
	// so that both text and images are preserved.
	if hasMultipart {
		var parts []json.RawMessage
		for _, block := range resp.Content {
			switch block.Type {
			case "text":
				part, _ := json.Marshal(map[string]string{"type": "text", "text": block.Text})
				parts = append(parts, part)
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
		combined := textParts[0]
		for i := 1; i < len(textParts); i++ {
			combined += textParts[i]
		}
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
		Usage: resp.Usage.toUsage(),
	}
}

// mapStopReason knows Bedrock's own reasons. The others are those of the Messages API.
func mapStopReason(reason string) string {
	switch reason {
	case "content_filtered", "guardrail_intervened":
		return "content_filter"
	case "malformed_model_output", "malformed_tool_use":
		// The answer is not whole, and there is no finish reason that says why.
		return "length"
	default:
		return anthropic.FinishReason(reason)
	}
}

func parseBedrockError(status int, body []byte, secrets ...string) *models.APIError {
	// Try Bedrock error format.
	var errResp struct {
		Message string `json:"message"`
		Type    string `json:"type"`
	}
	if err := json.Unmarshal(body, &errResp); err == nil && errResp.Message != "" {
		return &models.APIError{
			Status:         mapBedrockStatus(status),
			Type:           mapBedrockErrorType(status),
			Code:           fmt.Sprintf("provider_%d", status),
			Message:        common.RedactProviderText(errResp.Message, secrets...),
			ProviderStatus: status,
		}
	}

	// Redact before the cut: a cut inside a URL or token can leave part of a
	// credential that no longer reads as one.
	msg := common.ErrorExcerpt(body, common.DefaultErrorExcerptLength, secrets...)
	e := models.ErrUpstreamProvider(status, fmt.Sprintf("bedrock error (HTTP %d): %s", status, msg))
	e.ProviderStatus = status // A real HTTP refusal, not a synthetic gateway failure.
	return e
}

func mapBedrockStatus(status int) int {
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

func mapBedrockErrorType(status int) string {
	switch {
	case status == 401 || status == 403:
		return models.ErrTypeAuthentication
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

// askedModelID is the id Bedrock is asked for: model without the provider's name
// in front. An ARN has a slash of its own and is an id as it stands, but for the one
// that names a Claude, a model or an inference profile: what stands behind its slash is
// the plain id, and by that it is decided how to ask (usesConverse), as before.
// Routing goes by UpstreamModelName, which cuts that one too (see orgModelFor).
func askedModelID(model string) string {
	plain := resolveModelName(model)
	if strings.HasPrefix(model, "arn:") && !claudeID.MatchString(plain) {
		return model
	}
	return plain
}

// claudeID is Bedrock's own id of a Claude, with or without a region in front.
var claudeID = regexp.MustCompile(`^(?:[a-z-]+\.)?anthropic\.`)

func resolveModelName(model string) string {
	for i := 0; i < len(model); i++ {
		if model[i] == '/' {
			return model[i+1:]
		}
	}
	return model
}
