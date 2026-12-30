package models

import (
	"encoding/json"
	"log/slog"
)

// ImageRequest represents an OpenAI-compatible image generation request.
type ImageRequest struct {
	Model          string `json:"model"`
	Prompt         string `json:"prompt"`
	N              *int   `json:"n,omitempty"`
	Size           string `json:"size,omitempty"`            // "256x256"|"512x512"|"1024x1024"|"1792x1024"|"1024x1792"
	Quality        string `json:"quality,omitempty"`         // "standard"|"hd"
	ResponseFormat string `json:"response_format,omitempty"` // "url"|"b64_json"
	Style          string `json:"style,omitempty"`           // "natural"|"vivid"
	User           string `json:"user,omitempty"`

	Options MediaOptions `json:"-"` // the fields the gateway does not know
	Stream  bool         `json:"-"` // answered by the gateway, from the whole answer
	LeftOut []string     `json:"-"` // asked for and sent to no provider
}

// ImageResponse represents an OpenAI-compatible image generation response.
type ImageResponse struct {
	Created int64                      `json:"created"`
	Data    []ImageData                `json:"data"`
	Usage   *ImageUsage                `json:"usage,omitempty"`
	Extra   map[string]json.RawMessage `json:"-"`
}

// UnmarshalJSON preserves unknown top-level response fields (such as provider-reported cost).
func (r *ImageResponse) UnmarshalJSON(data []byte) error {
	type alias ImageResponse
	var raw map[string]json.RawMessage
	if err := json.Unmarshal(data, &raw); err != nil {
		return err
	}
	var a alias
	if err := json.Unmarshal(data, &a); err != nil {
		return err
	}
	*r = ImageResponse(a)
	delete(raw, "created")
	delete(raw, "data")
	delete(raw, "usage")
	if len(raw) > 0 {
		r.Extra = raw
	}
	return nil
}

// MarshalJSON re-emits known fields alongside preserved top-level extras.
func (r ImageResponse) MarshalJSON() ([]byte, error) {
	if len(r.Extra) == 0 {
		type alias ImageResponse
		return json.Marshal(alias(r))
	}
	out := make(map[string]any, len(r.Extra)+3)
	for k, v := range r.Extra {
		out[k] = v
	}
	out["created"] = r.Created
	out["data"] = r.Data
	if r.Usage != nil {
		out["usage"] = r.Usage
	}
	return json.Marshal(out)
}

// ReportedCostExtra returns vendor-reported cost fields from usage extras first,
// falling back to top-level response extras when usage carries none.
func (r *ImageResponse) ReportedCostExtra() map[string]json.RawMessage {
	if r == nil {
		return nil
	}
	if r.Usage != nil && len(r.Usage.Extra) > 0 {
		return r.Usage.Extra
	}
	if len(r.Extra) > 0 {
		return r.Extra
	}
	return nil
}

// ImageUsage is the token usage the gpt-image models report, which is what
// they are billed by. Extra retains provider-reported cost fields (e.g.
// OpenRouter's cost / cost_details / is_byok).
type ImageUsage struct {
	InputTokens        int                        `json:"input_tokens"`
	OutputTokens       int                        `json:"output_tokens"`
	TotalTokens        int                        `json:"total_tokens"`
	InputTokensDetails *ImageInputDetails         `json:"input_tokens_details,omitempty"`
	Extra              map[string]json.RawMessage `json:"-"`
}

// UnmarshalJSON preserves unknown usage fields such as vendor-reported cost.
func (u *ImageUsage) UnmarshalJSON(data []byte) error {
	type alias ImageUsage
	var raw map[string]json.RawMessage
	if err := json.Unmarshal(data, &raw); err != nil {
		return err
	}
	var a alias
	if err := json.Unmarshal(data, &a); err != nil {
		return err
	}
	*u = ImageUsage(a)
	delete(raw, "input_tokens")
	delete(raw, "output_tokens")
	delete(raw, "total_tokens")
	delete(raw, "input_tokens_details")
	if len(raw) > 0 {
		u.Extra = raw
	}
	return nil
}

// MarshalJSON re-emits known usage fields alongside preserved extras.
func (u ImageUsage) MarshalJSON() ([]byte, error) {
	if len(u.Extra) == 0 {
		type alias ImageUsage
		return json.Marshal(alias(u))
	}
	out := make(map[string]any, len(u.Extra)+4)
	for k, v := range u.Extra {
		out[k] = v
	}
	out["input_tokens"] = u.InputTokens
	out["output_tokens"] = u.OutputTokens
	out["total_tokens"] = u.TotalTokens
	if u.InputTokensDetails != nil {
		out["input_tokens_details"] = u.InputTokensDetails
	}
	return json.Marshal(out)
}

// Split is the usage by kind of token. What the usage does not tell apart is text in the
// request and picture in the answer. ok is false when it has no made token or cannot be
// right.
func (u *ImageUsage) Split() (textIn, imageIn, textOut, imageOut int, ok bool) {
	if u == nil || u.OutputTokens <= 0 || u.InputTokens < 0 {
		return 0, 0, 0, 0, false
	}
	var in, out ImageInputDetails
	if u.InputTokensDetails != nil {
		in = *u.InputTokensDetails
	}
	// Kept as it came: only newer models write it, and nobody else has to.
	// Unmarshal into a fresh struct so a non-object placeholder or partial
	// error falls back to zeroed details without discarding output token billing.
	if raw := u.Extra["output_tokens_details"]; len(raw) > 0 {
		var parsed ImageInputDetails
		if err := json.Unmarshal(raw, &parsed); err != nil {
			slog.Debug("ignoring malformed image output_tokens_details", "err", err)
		} else {
			out = parsed
		}
	}
	if min(in.TextTokens, in.ImageTokens, out.TextTokens, out.ImageTokens) < 0 {
		return 0, 0, 0, 0, false
	}
	textIn, imageIn = max(in.TextTokens, u.InputTokens-in.ImageTokens), in.ImageTokens
	textOut, imageOut = out.TextTokens, max(out.ImageTokens, u.OutputTokens-out.TextTokens)
	return textIn, imageIn, textOut, imageOut, true
}

// SVGUsage is what the model that wrote the svg of the answer used, beside the usage of the
// picture that it was drawn from. ok is false when the answer has no such counts.
func (r *ImageResponse) SVGUsage() (model string, input, output int, ok bool) {
	var used struct {
		Model        string        `json:"model"`
		InputTokens  ReportedCount `json:"input_tokens"`
		OutputTokens ReportedCount `json:"output_tokens"`
	}
	if r == nil || json.Unmarshal(r.Extra["svg_usage"], &used) != nil || used.Model == "" {
		return "", 0, 0, false
	}
	input, output = used.InputTokens.Int(), used.OutputTokens.Int()
	return used.Model, input, output, input+output > 0
}

// ImageInputDetails splits an image call's input tokens into text and image.
type ImageInputDetails struct {
	TextTokens  int `json:"text_tokens"`
	ImageTokens int `json:"image_tokens"`
}

// ImageData is a single generated image.
type ImageData struct {
	URL           string `json:"url,omitempty"`
	B64JSON       string `json:"b64_json,omitempty"`
	RevisedPrompt string `json:"revised_prompt,omitempty"`
}
