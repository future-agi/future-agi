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
	if registration.Auth == inspectionAuthCatalog || r.Method == http.MethodOptions || r.Method == http.MethodDelete {
		return "", nil
	}
	if r.Method == http.MethodGet && !strings.Contains(registration.Pattern, "realtime") && registration.Auth != inspectionAuthSpeech {
		return "", nil
	}
	schema := tenants.MetadataSchema(key.Metadata["org_id"])
	if schema == nil {
		return "", nil
	} // unavailable sync data must never block traffic
	var bodyMetadata json.RawMessage
	// Multipart/audio bodies are left untouched; callers use the metadata header.
	contentType := strings.ToLower(r.Header.Get("Content-Type"))
	if r.Body != nil && (contentType == "" || strings.Contains(contentType, "json")) {
		original := r.Body
		body, err := io.ReadAll(io.LimitReader(original, maxBodySize+1))
		// Preserve the original stream, including oversized/error bodies, for the
		// handler's existing request-size and syntax error handling.
		r.Body = &metadataReplayBody{Reader: io.MultiReader(bytes.NewReader(body), original), Closer: original}
		if err != nil || int64(len(body)) > maxBodySize {
			return "", nil
		}
		var envelope struct {
			Metadata json.RawMessage `json:"metadata"`
			Model    string          `json:"model"`
		}
		if err := json.Unmarshal(body, &envelope); err == nil {
			bodyMetadata = envelope.Metadata
			rc.Model = envelope.Model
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
