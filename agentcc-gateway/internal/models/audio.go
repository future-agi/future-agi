package models

import (
	"bytes"
	"encoding/json"
	"math"
	"mime"
	"unicode/utf8"
)

// SpeechRequest represents an OpenAI-compatible text-to-speech request.
type SpeechRequest struct {
	Model          string   `json:"model"`
	Input          string   `json:"input"`
	Voice          string   `json:"voice"`                     // "alloy"|"echo"|"fable"|"onyx"|"nova"|"shimmer"
	ResponseFormat string   `json:"response_format,omitempty"` // "mp3"|"opus"|"aac"|"flac"|"wav"|"pcm"
	Speed          *float64 `json:"speed,omitempty"`           // 0.25 to 4.0

	Options MediaOptions `json:"-"` // the fields the gateway does not know
	LeftOut []string     `json:"-"` // asked for and sent to no provider
}

// Characters is how many characters the request has a provider read: the text to say, and
// the instructions for the voice when it has some.
func (r *SpeechRequest) Characters() int {
	instructions := ""
	if raw := r.Options["instructions"]; json.Unmarshal(raw, &instructions) != nil {
		var sent bytes.Buffer // without the spaces between its values
		_ = json.Compact(&sent, raw)
		instructions = sent.String()
	}
	return utf8.RuneCountInString(r.Input) + utf8.RuneCountInString(instructions)
}

// TranscriptionRequest represents an OpenAI-compatible audio transcription request.
type TranscriptionRequest struct {
	Model                  string   `json:"model"`
	FileData               []byte   `json:"-"`                         // Audio file bytes (from multipart)
	FileName               string   `json:"-"`                         // Original filename
	Language               string   `json:"language,omitempty"`        // ISO-639-1
	Prompt                 string   `json:"prompt,omitempty"`          // Optional text to guide spelling and style
	ResponseFormat         string   `json:"response_format,omitempty"` // "json"|"text"|"srt"|"verbose_json"|"vtt"
	Temperature            *float64 `json:"temperature,omitempty"`
	TimestampGranularities []string `json:"timestamp_granularities,omitempty"` // "word"|"segment"; verbose_json only

	Options FormOptions `json:"-"` // the fields the gateway does not know
	Stream  bool        `json:"-"` // answered by the gateway, from the whole answer
	LeftOut []string    `json:"-"` // asked for and sent to no provider
}

// TranscriptionResponse is a transcription or translation as the upstream
// returned it. Body goes back to the caller unchanged, because verbose_json,
// text, srt and vtt do not fit one struct; Text is lifted out for logs and traces.
type TranscriptionResponse struct {
	Text        string `json:"text"`
	Body        []byte `json:"-"`
	ContentType string `json:"-"`
	// AudioSeconds is the length of the audio as the provider measured it, when it reports one.
	AudioSeconds float64 `json:"-"`
}

// NewTranscriptionResponse keeps an upstream body for pass-through. Its text is
// the "text" field of a JSON body, or the whole body for text, srt and vtt.
// When a JSON body carries a provider-measured audio length (usage.seconds or
// top-level duration), AudioSeconds is populated from it.
func NewTranscriptionResponse(body []byte, contentType string) (*TranscriptionResponse, error) {
	resp := &TranscriptionResponse{Body: body, ContentType: contentType}
	if mediaType, _, err := mime.ParseMediaType(contentType); err == nil && mediaType == "application/json" {
		var wire struct {
			Text     string  `json:"text"`
			Duration float64 `json:"duration"`
			Usage    *struct {
				Seconds float64 `json:"seconds"`
			} `json:"usage"`
		}
		if err := json.Unmarshal(body, &wire); err != nil {
			return nil, err
		}
		resp.Text = wire.Text
		if wire.Usage != nil && isPositiveFinite(wire.Usage.Seconds) {
			resp.AudioSeconds = wire.Usage.Seconds
		} else if isPositiveFinite(wire.Duration) {
			resp.AudioSeconds = wire.Duration
		}
		return resp, nil
	}
	resp.Text = string(body)
	return resp, nil
}

func isPositiveFinite(v float64) bool {
	return v > 0 && !math.IsNaN(v) && !math.IsInf(v, 0)
}

// TranslationRequest represents an OpenAI-compatible audio translation request.
// Translates audio in any language to English text.
type TranslationRequest struct {
	Model          string   `json:"model"`
	FileData       []byte   `json:"-"`                         // Audio file bytes (from multipart)
	FileName       string   `json:"-"`                         // Original filename
	Prompt         string   `json:"prompt,omitempty"`          // Optional text to guide translation
	ResponseFormat string   `json:"response_format,omitempty"` // "json"|"text"|"srt"|"verbose_json"|"vtt"
	Temperature    *float64 `json:"temperature,omitempty"`
}

// TranslationResponse has the same shape and pass-through rules as a transcription.
type TranslationResponse = TranscriptionResponse

// AudioStreamChunk represents a single chunk in a streaming TTS response.
type AudioStreamChunk struct {
	Index       int    `json:"index"`
	ContentType string `json:"content_type"`
	Data        string `json:"data"` // base64-encoded audio bytes
	Done        bool   `json:"done,omitempty"`
}
