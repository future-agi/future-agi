package models

// Request metadata keys the video lifecycle, the budget plugin and the cost
// plugin pass to each other on RequestContext.Metadata. The server owns every
// one of them: callers cannot set them through the x-agentcc-metadata header
// or a body metadata field (the server's isBlockedMetadataKey lists each one
// by name). A new video_* key written for internal use is added here and to
// that list.
const (
	// MetadataVideoID is the ID of the video job a request accepted, or the
	// job whose settlement the post-plugins are observing.
	MetadataVideoID = "video_id"
	// MetadataVideoSettlement is VideoSettlementDirect on the post-plugin run
	// of a durable video settlement, which has already recorded the job's
	// spend against every budget scope it reserved.
	MetadataVideoSettlement = "video_settlement"
	// MetadataVideoCostUSD is a settled video job's cost in USD, which the
	// cost plugin records as the cost of a video request.
	MetadataVideoCostUSD = "video_cost_usd"
	// MetadataVideoGlobalScopes is the JSON list of gateway-wide budget
	// reservations the budget plugin computed for a video submission.
	MetadataVideoGlobalScopes = "video_global_scopes"
	// MetadataVideoWire is the request dialect a video submission arrived in.
	MetadataVideoWire = "video_wire"
)

// VideoSettlementDirect is the MetadataVideoSettlement value the durable video
// settlement sets, so the budget plugin does not record that spend again.
const VideoSettlementDirect = "direct"

// VideoGenerationRequest is the provider-facing video generation request.
type VideoGenerationRequest struct {
	Model               string          `json:"model"`
	Prompt              string          `json:"prompt"`
	InputImage          *InputImageData `json:"input_image,omitempty"`
	Duration            float64         `json:"duration,omitempty"`
	Width               int             `json:"width,omitempty"`
	Height              int             `json:"height,omitempty"`
	FPS                 int             `json:"fps,omitempty"`
	NumVariants         int             `json:"n,omitempty"`
	Style               string          `json:"style,omitempty"`
	AspectRatio         string          `json:"aspect_ratio,omitempty"`
	RemixSourceVideoURL string          `json:"remix_source_video_url,omitempty"`
}

// InputImageData represents decoded image data for video generation.
type InputImageData struct {
	Data      []byte `json:"-"`
	MediaType string `json:"media_type"`
	URL       string `json:"url,omitempty"`
}

// VideoSubmitResponse is the provider's response after submitting a video job.
type VideoSubmitResponse struct {
	ProviderJobID    string `json:"provider_job_id"`
	Status           string `json:"status"`
	EstimatedSeconds int    `json:"estimated_seconds,omitempty"`
}

// VideoStatusResponse is the provider's response for video job status.
type VideoStatusResponse struct {
	ProviderJobID string                `json:"provider_job_id"`
	Status        string                `json:"status"`
	Progress      int                   `json:"progress"`
	Videos        []ProviderVideoOutput `json:"videos,omitempty"`
	Error         string                `json:"error,omitempty"`
}

// ProviderVideoOutput represents a single video output from a provider.
type ProviderVideoOutput struct {
	URL             string  `json:"url"`
	ContentType     string  `json:"content_type"`
	DurationSeconds float64 `json:"duration_seconds"`
	Width           int     `json:"width"`
	Height          int     `json:"height"`
	FileSizeBytes   int64   `json:"file_size_bytes"`
}
