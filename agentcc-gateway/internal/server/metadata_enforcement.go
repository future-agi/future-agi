package server

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"reflect"
	"sort"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Metadata enforcement runs before handler admission, caching, rate limits and
// provider calls. Discovery and retrieval do not create inference requests.
func enforceCallerMetadata(r *http.Request, registration RouteInspection, key *auth.APIKey, tenants *tenant.Store, rc *models.RequestContext, maxBodySize int64) (string, *models.APIError) {
	if key.MetadataEnforcement != "log_only" && key.MetadataEnforcement != "reject" {
		return "", nil
	}
	if !metadataInferenceRequest(r, registration) {
		return "", nil
	}

	schema := tenants.MetadataSchema(key.Metadata["org_id"])
	if schema == nil {
		reason := "metadata validation unavailable: organization schema has not synced"
		rc.Metadata[metadataErrorKey] = reason
		return reason, nil
	} // Preserve availability, but make bypassed validation visible in request logs.
	var bodyMetadata json.RawMessage
	// Multipart/audio bodies are left untouched; callers use the metadata header.
	contentType := strings.ToLower(r.Header.Get("Content-Type"))
	if r.Body != nil && (contentType == "" || strings.Contains(contentType, "json")) {
		original := r.Body
		body, err := io.ReadAll(io.LimitReader(original, maxBodySize+1))
		// Preserve the handler's body error/size policy. Replaying a partial
		// read after an I/O error could turn truncated input into a valid call.
		if err != nil {
			return "", models.ErrBadRequest("read_error", "Failed to read request body")
		}
		if int64(len(body)) > maxBodySize {
			return "", &models.APIError{Status: http.StatusRequestEntityTooLarge, Type: models.ErrTypeInvalidRequest, Code: "request_too_large", Message: fmt.Sprintf("Request body exceeds maximum size of %d bytes", maxBodySize)}
		}
		r.Body = &metadataReplayBody{Reader: bytes.NewReader(body), Closer: original}
		var envelope struct {
			Metadata json.RawMessage `json:"metadata"`
			Model    string          `json:"model"`
			Request  *struct {
				Metadata json.RawMessage `json:"metadata"`
				Model    string          `json:"model"`
			} `json:"request"`
		}
		if err := json.Unmarshal(body, &envelope); err == nil {
			bodyMetadata = envelope.Metadata
			rc.Model = envelope.Model
			if registration.Pattern == "/v1/scheduled" && envelope.Request != nil {
				bodyMetadata = envelope.Request.Metadata
				rc.Model = envelope.Request.Model
			}
		}
	}
	applyCallerMetadata(rc, r, bodyMetadata)
	errors := validateCallerMetadata(rc.CallerMetadata, schema.Properties)
	if reason := rc.Metadata[metadataErrorKey]; reason != "" {
		errors = append([]string{reason}, errors...)
	}
	if len(bodyMetadata) > 0 && !bytes.Equal(bytes.TrimSpace(bodyMetadata), []byte("null")) {
		var object map[string]json.RawMessage
		if json.Unmarshal(bodyMetadata, &object) != nil || object == nil {
			errors = append([]string{"metadata must be a JSON object"}, errors...)
		}
	}
	if len(errors) == 0 {
		return "", nil
	}
	reason := strings.Join(errors, "; ")
	rc.Metadata[metadataErrorKey] = reason
	if key.MetadataEnforcement == "reject" {
		return reason, &models.APIError{Status: http.StatusBadRequest, Type: models.ErrTypeInvalidRequest, Code: "metadata_required", Message: reason}
	}
	return reason, nil
}

type metadataReplayBody struct {
	io.Reader
	io.Closer
}

// Raw caller values retain JSON types; key defaults and internal metadata never
// satisfy a required dimension. This shares parsing/precedence with request logs.
func validateCallerMetadata(values map[string]json.RawMessage, properties []tenant.MetadataPropertySchema) []string {
	properties = append([]tenant.MetadataPropertySchema(nil), properties...)
	sort.Slice(properties, func(i, j int) bool { return properties[i].Name < properties[j].Name })
	var errors []string
	for _, property := range properties {
		raw, present := values[property.Name]
		var value any
		if present {
			_ = json.Unmarshal(raw, &value)
		}
		empty := value == nil
		if s, ok := value.(string); ok {
			empty = strings.TrimSpace(s) == ""
		}
		if property.Required && (!present || empty) {
			errors = append(errors, "Missing required property: "+property.Name)
			continue
		}
		if !present {
			continue
		}
		valid := true
		switch property.PropertyType {
		case "string":
			_, valid = value.(string)
		case "number":
			_, valid = value.(float64)
		case "boolean":
			_, valid = value.(bool)
		case "enum":
			if len(property.AllowedValues) > 0 {
				valid = false
				for _, allowed := range property.AllowedValues {
					// Normalize config/test integers to the same JSON number representation.
					normalized, _ := json.Marshal(allowed)
					var candidate any
					_ = json.Unmarshal(normalized, &candidate)
					if reflect.DeepEqual(value, candidate) {
						valid = true
						break
					}
				}
				if !valid {
					errors = append(errors, fmt.Sprintf("Property '%s' must match an allowed value", property.Name))
				}
			}
		}
		if !valid && property.PropertyType != "enum" {
			errors = append(errors, fmt.Sprintf("Property '%s' must be a %s", property.Name, property.PropertyType))
		}
	}
	return errors
}

// Enforce only inference submissions. CRUD, cancellation, discovery, counting,
// MCP and A2A have separate request contracts and must not inherit this policy.
func metadataInferenceRequest(r *http.Request, registration RouteInspection) bool {
	if r.Method == http.MethodPost {
		switch registration.Pattern {
		case "/v1/chat/completions", "/v1/completions", "/v1/responses", "/v1/messages",
			"/v1/embeddings", "/v1/images/generations", "/v1/audio/speech",
			"/v1/audio/speech/stream", "/v1/audio/transcriptions", "/v1/audio/translations",
			"/v1/rerank", "/v1/videos", "/v1/scheduled", "/v1/decisions", "/v1/systemone",
			"/v1/ocr", "/v1/search", "/v1/threads/runs", "/v1/threads/{thread_id}/runs":
			return true
		}
		if registration.Discriminator == "genai-action" {
			// Match the router-owned action, not the inspection operation label,
			// which includes a prefix and is not the native API action name.
			_, action, _ := strings.Cut(r.URL.Query().Get("model_action"), ":")
			switch action {
			case "generateContent", "streamGenerateContent", "embedContent":
				return true
			}
		}
	}
	return r.Method == http.MethodGet && (registration.Auth == inspectionAuthRealtime || registration.Auth == inspectionAuthSpeech)
}
