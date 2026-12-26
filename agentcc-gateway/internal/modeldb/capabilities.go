package modeldb

import (
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// CapabilityFlags tracks what features a model supports.
type CapabilityFlags struct {
	FunctionCalling   bool `json:"function_calling"`
	ParallelToolCalls bool `json:"parallel_tool_calls"`
	Vision            bool `json:"vision"`
	AudioInput        bool `json:"audio_input"`
	AudioOutput       bool `json:"audio_output"`
	PDFInput          bool `json:"pdf_input"`
	Streaming         bool `json:"streaming"`
	ResponseSchema    bool `json:"response_schema"`
	SystemMessages    bool `json:"system_messages"`
	PromptCaching     bool `json:"prompt_caching"`
	Reasoning         bool `json:"reasoning"`

	// The price table often leaves a flag out of an entry for a model that
	// has the capability, and each refresh adds entries that do. These mark
	// the validated flags the table did not state, which validation does not
	// refuse on: a gap in the data must not turn a working request into a 400.
	FunctionCallingUnstated bool `json:"-"`
	VisionUnstated          bool `json:"-"`
	ResponseSchemaUnstated  bool `json:"-"`
}

// ValidateRequest checks if the model supports the features used in the request.
// Returns ("", true) if OK, or (reason, false) if a capability is missing.
func (c *CapabilityFlags) ValidateRequest(req *models.ChatCompletionRequest) (string, bool) {
	// Check tool/function calling.
	offered, _ := req.OfferedTools()
	if len(offered) > 0 && !c.FunctionCalling && !c.FunctionCallingUnstated {
		return "model does not support function calling / tools", false
	}

	// Check vision (image content in messages).
	if hasImageContent(req.RequiredMessages()) && !c.Vision && !c.VisionUnstated {
		return "model does not support vision / image input", false
	}

	// Check structured output / JSON schema.
	if format := req.RequiredFormat(); format != nil && format.Type == "json_schema" && !c.ResponseSchema && !c.ResponseSchemaUnstated {
		return "model does not support structured output (json_schema response format)", false
	}

	return "", true
}

// hasImageContent checks if any message contains image_url content parts.
func hasImageContent(messages []models.Message) bool {
	for _, msg := range messages {
		if msg.Content == nil {
			continue
		}
		if msg.ParsedContent().HasImage {
			return true
		}
	}
	return false
}
