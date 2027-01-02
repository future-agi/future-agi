package models

import (
	"bytes"
	"encoding/binary"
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
	// Usage holds token and/or provider-reported cost metadata when the upstream
	// JSON body reports a usage object (e.g. token-priced transcription models).
	Usage *Usage `json:"-"`
}

// NewTranscriptionResponse keeps an upstream body for pass-through. Its text is
// the "text" field of a JSON body, or the whole body for text, srt and vtt.
// When a JSON body carries a provider-measured audio length (usage.seconds or
// top-level duration), AudioSeconds is populated from it. Token counters and
// provider-reported cost fields in usage are also extracted into Usage.
func NewTranscriptionResponse(body []byte, contentType string) (*TranscriptionResponse, error) {
	resp := &TranscriptionResponse{Body: body, ContentType: contentType}
	if mediaType, _, err := mime.ParseMediaType(contentType); err == nil && mediaType == "application/json" {
		var wire struct {
			Text     string          `json:"text"`
			Duration float64         `json:"duration"`
			Usage    json.RawMessage `json:"usage"`
		}
		if err := json.Unmarshal(body, &wire); err != nil {
			return nil, err
		}
		resp.Text = wire.Text
		var seconds float64
		if len(bytes.TrimSpace(wire.Usage)) > 0 && !bytes.Equal(bytes.TrimSpace(wire.Usage), []byte("null")) {
			var secWire struct {
				Seconds      float64       `json:"seconds"`
				InputTokens  ReportedCount `json:"input_tokens"`
				OutputTokens ReportedCount `json:"output_tokens"`
				PromptTokens ReportedCount `json:"prompt_tokens"`
				CompTokens   ReportedCount `json:"completion_tokens"`
				TotalTokens  ReportedCount `json:"total_tokens"`
			}
			if err := json.Unmarshal(wire.Usage, &secWire); err != nil {
				return nil, err
			}
			seconds = secWire.Seconds
			in := secWire.PromptTokens
			if in.Pointer() == nil && secWire.InputTokens.Pointer() != nil {
				in = secWire.InputTokens
			}
			out := secWire.CompTokens
			if out.Pointer() == nil && secWire.OutputTokens.Pointer() != nil {
				out = secWire.OutputTokens
			}
			var vendor Usage
			_ = json.Unmarshal(wire.Usage, &vendor)
			if in.Pointer() != nil || out.Pointer() != nil || secWire.TotalTokens.Pointer() != nil || vendor.Cost != nil || vendor.CostDecimal != "" || len(vendor.Extra) > 0 {
				u := ReportedUsage(in, out, secWire.TotalTokens)
				u.Cost, u.CostDecimal, u.IsByok, u.CostDetails = vendor.Cost, vendor.CostDecimal, vendor.IsByok, vendor.CostDetails
				if len(vendor.Extra) > 0 {
					u.Extra = vendor.Extra
				}
				resp.Usage = u
			}
		}
		if isPositiveFinite(seconds) {
			resp.AudioSeconds = seconds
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

// WAVDurationSeconds parses a RIFF/WAVE header and returns the audio length in
// seconds when valid. Only uncompressed PCM (format 1) and IEEE float (format 3)
// with a single fmt chunk and a single data chunk are accepted; non-WAV,
// compressed, multi-data-chunk, or truncated inputs return (0, false) so callers
// fall back to conservative byte-size pricing.
func WAVDurationSeconds(data []byte) (float64, bool) {
	if len(data) < 44 || string(data[0:4]) != "RIFF" || string(data[8:12]) != "WAVE" {
		return 0, false
	}
	var (
		sampleRate    uint32
		channels      uint16
		bitsPerSample uint16
		dataSize      uint32
		seenFmt       bool
		dataChunks    int
	)

	offset := 12
	for offset+8 <= len(data) {
		chunkID := string(data[offset : offset+4])
		chunkSize := int(binary.LittleEndian.Uint32(data[offset+4 : offset+8]))
		chunkStart := offset + 8
		chunkEnd := chunkStart + chunkSize
		if chunkSize < 0 || chunkEnd < chunkStart || chunkEnd > len(data) {
			return 0, false
		}
		switch chunkID {
		case "fmt ":
			if seenFmt || chunkSize < 16 {
				return 0, false
			}
			seenFmt = true
			audioFormat := binary.LittleEndian.Uint16(data[chunkStart : chunkStart+2])
			if audioFormat != 1 && audioFormat != 3 {
				return 0, false
			}
			channels = binary.LittleEndian.Uint16(data[chunkStart+2 : chunkStart+4])
			sampleRate = binary.LittleEndian.Uint32(data[chunkStart+4 : chunkStart+8])
			blockAlign := binary.LittleEndian.Uint16(data[chunkStart+12 : chunkStart+14])
			bitsPerSample = binary.LittleEndian.Uint16(data[chunkStart+14 : chunkStart+16])
			if channels == 0 || channels > 16 || sampleRate < 4000 || sampleRate > 384000 {
				return 0, false
			}
			switch bitsPerSample {
			case 8, 16, 24, 32, 64:
			default:
				return 0, false
			}
			if blockAlign != 0 && blockAlign != channels*(bitsPerSample/8) {
				return 0, false
			}
		case "data":
			dataChunks++
			if dataChunks > 1 {
				return 0, false
			}
			dataSize = uint32(chunkSize)
		}
		offset = chunkEnd
		if chunkSize%2 == 1 {
			offset++
		}
	}
	if !seenFmt || dataChunks != 1 || sampleRate == 0 || channels == 0 || bitsPerSample == 0 || dataSize == 0 {
		return 0, false
	}
	bytesPerSecond := float64(sampleRate) * float64(channels) * float64(bitsPerSample) / 8.0
	if bytesPerSecond <= 0 {
		return 0, false
	}
	return float64(dataSize) / bytesPerSecond, true
}
