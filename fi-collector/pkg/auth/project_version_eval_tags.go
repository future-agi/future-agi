package auth

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"math"
	"strconv"
	"strings"
	"unicode/utf8"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"go.opentelemetry.io/collector/pdata/pcommon"
)

// resourceEvalTagsKey is the OTLP resource attribute set by the SDK register()
// call to a JSON array of eval tag objects (or a structured OTLP ArrayValue of
// KeyValueList objects).
const resourceEvalTagsKey = "eval_tags"

// MaxEvalTagsPerProjectVersion bounds how many eval tags one project version
// creation resolves under the project row lock.
const MaxEvalTagsPerProjectVersion = 128

const (
	maxEvalTemplateNameRunes = 2000 // model_hub_evaltemplate.name varchar(2000)
	maxCustomEvalNameRunes   = 255  // tracer_custom_eval_config.name varchar(255)
	maxCustomEvalModelRunes  = 255  // tracer_custom_eval_config.model varchar(255)
)

// EvalTagInput is one validated eval_tags entry extracted from an OTLP
// resource attribute, ready to resolve its EvalTemplate and get-or-create its
// CustomEvalConfig on project-version creation.
type EvalTagInput struct {
	EvalName       string
	CustomEvalName string
	// Mapping is nil when omitted or JSON null on the wire, or a map whose
	// values are nil or attribute-path strings (matching Django's
	// require_mapping_paths).
	Mapping map[string]any
	// Model is nil when omitted or JSON null on the wire.
	Model *string
	// Type and Value are sanitized JSON values written verbatim to
	// tracer_project_version.eval_tags (nil encodes as JSON null).
	Type  any
	Value any
}

type storedEvalTag struct {
	CustomEvalConfigID string `json:"custom_eval_config_id"`
	Type               any    `json:"type"`
	Value              any    `json:"value"`
}

func validPGText(s string) bool {
	return utf8.ValidString(s) && !strings.ContainsRune(s, 0)
}

func validPGTextLen(s string, maxRunes int) bool {
	return validPGText(s) && utf8.RuneCountInString(s) <= maxRunes
}

// hasNonEmptyEvalTagsValue reports whether v carries a non-empty eval_tags
// attribute worth capturing for version creation. Empty values are skipped so
// another resource of the same version carrying eval_tags can supply them.
func hasNonEmptyEvalTagsValue(v pcommon.Value) bool {
	switch v.Type() {
	case pcommon.ValueTypeEmpty:
		return false
	case pcommon.ValueTypeStr:
		s := strings.TrimSpace(v.Str())
		return s != "" && s != "[]" && s != "null"
	case pcommon.ValueTypeSlice:
		return v.Slice().Len() > 0
	default:
		return true
	}
}

func decodeStrictJSON(raw string) (any, error) {
	dec := json.NewDecoder(strings.NewReader(raw))
	dec.UseNumber()
	var decoded any
	if err := dec.Decode(&decoded); err != nil {
		return nil, err
	}
	var trailing any
	if err := dec.Decode(&trailing); err != io.EOF {
		return nil, errors.New("trailing tokens after JSON value")
	}
	return decoded, nil
}

// parseEvalTagsValue parses an OTLP resource attribute value for eval_tags
// (either a JSON-encoded array string, as SDK register() sends, or a
// structured OTLP ArrayValue of KeyValueList objects). Invalid entries are
// skipped and counted rather than failing span ingestion.
func parseEvalTagsValue(v pcommon.Value) ([]EvalTagInput, int) {
	switch v.Type() {
	case pcommon.ValueTypeEmpty:
		return nil, 0
	case pcommon.ValueTypeStr:
		raw := strings.TrimSpace(v.Str())
		if raw == "" {
			return nil, 0
		}
		decoded, err := decodeStrictJSON(raw)
		if err != nil {
			return nil, 1
		}
		if decoded == nil {
			return nil, 0
		}
		items, ok := decoded.([]any)
		if !ok {
			return nil, 1
		}
		return parseEvalTagEntries(items)
	case pcommon.ValueTypeSlice:
		if v.Slice().Len() == 0 {
			return nil, 0
		}
		return parseEvalTagEntries(v.Slice().AsRaw())
	default:
		return nil, 1
	}
}

func parseEvalTagEntries(items []any) ([]EvalTagInput, int) {
	if len(items) == 0 {
		return nil, 0
	}
	skipped := 0
	if len(items) > MaxEvalTagsPerProjectVersion {
		skipped += len(items) - MaxEvalTagsPerProjectVersion
		items = items[:MaxEvalTagsPerProjectVersion]
	}
	parsed := make([]EvalTagInput, 0, len(items))
	for _, item := range items {
		tag, ok := parseEvalTagEntry(item)
		if !ok {
			skipped++
			continue
		}
		parsed = append(parsed, tag)
	}
	if len(parsed) == 0 {
		return nil, skipped
	}
	return parsed, skipped
}

func parseEvalTagEntry(entry any) (EvalTagInput, bool) {
	obj, ok := entry.(map[string]any)
	if !ok || obj == nil {
		return EvalTagInput{}, false
	}
	evalName, ok := obj["eval_name"].(string)
	if !ok || evalName == "" || !validPGTextLen(evalName, maxEvalTemplateNameRunes) {
		return EvalTagInput{}, false
	}
	customEvalName, ok := obj["custom_eval_name"].(string)
	if !ok || customEvalName == "" || !validPGTextLen(customEvalName, maxCustomEvalNameRunes) {
		return EvalTagInput{}, false
	}
	mapping, ok := parseEvalTagMapping(obj["mapping"])
	if !ok {
		return EvalTagInput{}, false
	}
	var model *string
	if rawModel, exists := obj["model"]; exists && rawModel != nil {
		ms, ok := rawModel.(string)
		if !ok || !validPGTextLen(ms, maxCustomEvalModelRunes) {
			return EvalTagInput{}, false
		}
		model = &ms
	}
	tagType, ok := sanitizeEvalTagJSONValue(obj["type"])
	if !ok {
		return EvalTagInput{}, false
	}
	tagValue, ok := sanitizeEvalTagJSONValue(obj["value"])
	if !ok {
		return EvalTagInput{}, false
	}
	return EvalTagInput{
		EvalName:       evalName,
		CustomEvalName: customEvalName,
		Mapping:        mapping,
		Model:          model,
		Type:           tagType,
		Value:          tagValue,
	}, true
}

// parseEvalTagMapping mirrors Django's _process_eval_tags and
// require_mapping_paths: accepts nil, a JSON object of string/nil path values,
// or a JSON-encoded string of one.
func parseEvalTagMapping(raw any) (map[string]any, bool) {
	if raw == nil {
		return nil, true
	}
	if s, ok := raw.(string); ok {
		decoded, err := decodeStrictJSON(s)
		if err != nil {
			return nil, false
		}
		if decoded == nil {
			return nil, true
		}
		raw = decoded
	}
	m, ok := raw.(map[string]any)
	if !ok {
		return nil, false
	}
	return validateEvalTagMapping(m)
}

func validateEvalTagMapping(m map[string]any) (map[string]any, bool) {
	if m == nil {
		return nil, true
	}
	out := make(map[string]any, len(m))
	for k, v := range m {
		if !validPGText(k) {
			return nil, false
		}
		switch tv := v.(type) {
		case nil:
			out[k] = nil
		case string:
			if !validPGText(tv) {
				return nil, false
			}
			out[k] = tv
		default:
			return nil, false
		}
	}
	return out, true
}

func validateEvalTagInput(tag EvalTagInput) (EvalTagInput, bool) {
	if tag.EvalName == "" || !validPGTextLen(tag.EvalName, maxEvalTemplateNameRunes) {
		return EvalTagInput{}, false
	}
	if tag.CustomEvalName == "" || !validPGTextLen(tag.CustomEvalName, maxCustomEvalNameRunes) {
		return EvalTagInput{}, false
	}
	if tag.Model != nil && !validPGTextLen(*tag.Model, maxCustomEvalModelRunes) {
		return EvalTagInput{}, false
	}
	mapping, ok := validateEvalTagMapping(tag.Mapping)
	if !ok {
		return EvalTagInput{}, false
	}
	tagType, ok := sanitizeEvalTagJSONValue(tag.Type)
	if !ok {
		return EvalTagInput{}, false
	}
	tagValue, ok := sanitizeEvalTagJSONValue(tag.Value)
	if !ok {
		return EvalTagInput{}, false
	}
	var modelCopy *string
	if tag.Model != nil {
		m := *tag.Model
		modelCopy = &m
	}
	return EvalTagInput{
		EvalName:       tag.EvalName,
		CustomEvalName: tag.CustomEvalName,
		Mapping:        mapping,
		Model:          modelCopy,
		Type:           tagType,
		Value:          tagValue,
	}, true
}

// sanitizeEvalTagJSONValue replaces non-finite floats (NaN, +/-Inf, or JSON
// numbers that overflow float64 such as 1e400) with nil and rejects invalid
// UTF-8 or NUL bytes that PostgreSQL jsonb does not allow.
func sanitizeEvalTagJSONValue(val any) (any, bool) {
	switch v := val.(type) {
	case nil, bool, int, int64, uint64, []byte:
		return v, true
	case string:
		if !validPGText(v) {
			return nil, false
		}
		return v, true
	case json.Number:
		if i, err := v.Int64(); err == nil {
			return i, true
		}
		f, err := v.Float64()
		if math.IsNaN(f) || math.IsInf(f, 0) {
			return nil, true
		}
		if err != nil && !errors.Is(err, strconv.ErrRange) {
			return nil, false
		}
		return f, true
	case float64:
		if math.IsNaN(v) || math.IsInf(v, 0) {
			return nil, true
		}
		return v, true
	case []any:
		out := make([]any, len(v))
		for i, elem := range v {
			sanitized, ok := sanitizeEvalTagJSONValue(elem)
			if !ok {
				return nil, false
			}
			out[i] = sanitized
		}
		return out, true
	case map[string]any:
		out := make(map[string]any, len(v))
		for k, elem := range v {
			if !validPGText(k) {
				return nil, false
			}
			sanitized, ok := sanitizeEvalTagJSONValue(elem)
			if !ok {
				return nil, false
			}
			out[k] = sanitized
		}
		return out, true
	default:
		return nil, false
	}
}

// evalTemplateLookupQuery mirrors Django's _get_eval_template workspace and
// built-in visibility rules (futureagi/tracer/utils/otel.py):
//   - the project's workspace must belong to the project's organization, be
//     active and not deleted;
//   - built-in system templates (owner='system', organization_id IS NULL,
//     workspace_id IS NULL) are visible to every active workspace;
//   - organization templates are visible when in the project's own workspace,
//     or (when the project's workspace is a default workspace) in any default
//     workspace of the organization or legacy workspace_id IS NULL;
//   - soft-deleted templates are excluded.
const evalTemplateLookupQuery = `
SELECT t.name, t.id::text
FROM accounts_workspace pw
JOIN model_hub_evaltemplate t ON t.deleted = false AND t.name = ANY($3::text[])
WHERE pw.id = $2
  AND pw.organization_id = $1
  AND pw.is_active = true
  AND pw.deleted = false
  AND (
    (t.owner = 'system' AND t.organization_id IS NULL AND t.workspace_id IS NULL)
    OR (
      t.organization_id = $1
      AND (
        t.workspace_id = pw.id
        OR (
          pw.is_default = true
          AND (
            t.workspace_id IS NULL
            OR EXISTS (
              SELECT 1 FROM accounts_workspace tw
              WHERE tw.id = t.workspace_id
                AND tw.is_default = true
                AND tw.organization_id = $1
            )
          )
        )
      )
    )
  )`

const customEvalConfigsLookupQuery = `
SELECT DISTINCT ON (name) name, id::text
FROM tracer_custom_eval_config
WHERE project_id = $1 AND name = ANY($2::text[]) AND NOT deleted
ORDER BY name, created_at DESC, id DESC`

const insertCustomEvalConfigQuery = `
INSERT INTO tracer_custom_eval_config (
	id, project_id, eval_template_id, name,
	config, mapping, filters, error_localizer, model,
	created_at, updated_at, deleted
) VALUES (
	$1, $2, $3, $4,
	'{}'::jsonb, $5::jsonb, '{}'::jsonb, false, $6,
	clock_timestamp(), clock_timestamp(), false
)
ON CONFLICT (name, project_id) WHERE NOT deleted DO NOTHING
RETURNING id::text`

const selectCustomEvalConfigByNameQuery = `
SELECT id::text
FROM tracer_custom_eval_config
WHERE project_id = $1 AND name = $2 AND NOT deleted
ORDER BY created_at DESC, id DESC
LIMIT 1`

// resolveAndCreateEvalTags resolves EvalTemplates in scope, gets or creates
// CustomEvalConfig rows inside tx, and returns the serialized JSONB payload
// for tracer_project_version.eval_tags.
func resolveAndCreateEvalTags(ctx context.Context, tx pgx.Tx, orgID, workspaceID, projectID string, rawTags []EvalTagInput) ([]byte, int, error) {
	if len(rawTags) == 0 {
		return []byte("[]"), 0, nil
	}
	skipped := 0
	if len(rawTags) > MaxEvalTagsPerProjectVersion {
		skipped += len(rawTags) - MaxEvalTagsPerProjectVersion
		rawTags = rawTags[:MaxEvalTagsPerProjectVersion]
	}
	valid := make([]EvalTagInput, 0, len(rawTags))
	seenTemplateNames := make(map[string]struct{}, len(rawTags))
	templateNames := make([]string, 0, len(rawTags))
	for _, raw := range rawTags {
		tag, ok := validateEvalTagInput(raw)
		if !ok {
			skipped++
			continue
		}
		valid = append(valid, tag)
		if _, seen := seenTemplateNames[tag.EvalName]; !seen {
			seenTemplateNames[tag.EvalName] = struct{}{}
			templateNames = append(templateNames, tag.EvalName)
		}
	}
	if len(valid) == 0 {
		return []byte("[]"), skipped, nil
	}

	templates, err := lookupEvalTemplates(ctx, tx, orgID, workspaceID, templateNames)
	if err != nil {
		return nil, skipped, err
	}

	type resolvedTag struct {
		tag        EvalTagInput
		templateID string
	}
	resolved := make([]resolvedTag, 0, len(valid))
	seenConfigNames := make(map[string]struct{}, len(valid))
	configNames := make([]string, 0, len(valid))
	for _, tag := range valid {
		templateID, ok := templates[tag.EvalName]
		if !ok {
			skipped++
			continue
		}
		resolved = append(resolved, resolvedTag{tag: tag, templateID: templateID})
		if _, seen := seenConfigNames[tag.CustomEvalName]; !seen {
			seenConfigNames[tag.CustomEvalName] = struct{}{}
			configNames = append(configNames, tag.CustomEvalName)
		}
	}
	if len(resolved) == 0 {
		return []byte("[]"), skipped, nil
	}

	existingConfigs, err := lookupCustomEvalConfigs(ctx, tx, projectID, configNames)
	if err != nil {
		return nil, skipped, err
	}

	finalTags := make([]storedEvalTag, 0, len(resolved))
	for _, item := range resolved {
		configID, err := getOrCreateCustomEvalConfig(ctx, tx, projectID, item.templateID, item.tag, existingConfigs)
		if err != nil {
			return nil, skipped, err
		}
		finalTags = append(finalTags, storedEvalTag{
			CustomEvalConfigID: configID,
			Type:               item.tag.Type,
			Value:              item.tag.Value,
		})
	}
	encoded, err := json.Marshal(finalTags)
	if err != nil {
		return nil, skipped, err
	}
	return encoded, skipped, nil
}

// lookupEvalTemplates returns each requested name that resolves unambiguously
// to exactly one visible EvalTemplate in scope. Missing and ambiguous names
// are omitted from the returned map.
func lookupEvalTemplates(ctx context.Context, tx pgx.Tx, orgID, workspaceID string, names []string) (map[string]string, error) {
	rows, err := tx.Query(ctx, evalTemplateLookupQuery, orgID, workspaceID, names)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	found := make(map[string]string, len(names))
	counts := make(map[string]int, len(names))
	for rows.Next() {
		var name, id string
		if err := rows.Scan(&name, &id); err != nil {
			return nil, err
		}
		counts[name]++
		if counts[name] == 1 {
			found[name] = id
		} else {
			delete(found, name)
		}
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}
	return found, nil
}

func lookupCustomEvalConfigs(ctx context.Context, tx pgx.Tx, projectID string, names []string) (map[string]string, error) {
	rows, err := tx.Query(ctx, customEvalConfigsLookupQuery, projectID, names)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	existing := make(map[string]string, len(names))
	for rows.Next() {
		var name, id string
		if err := rows.Scan(&name, &id); err != nil {
			return nil, err
		}
		existing[name] = id
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}
	return existing, nil
}

func getOrCreateCustomEvalConfig(ctx context.Context, tx pgx.Tx, projectID, templateID string, tag EvalTagInput, existing map[string]string) (string, error) {
	if id, ok := existing[tag.CustomEvalName]; ok {
		return id, nil
	}
	var mappingArg any
	if tag.Mapping != nil {
		b, err := json.Marshal(tag.Mapping)
		if err != nil {
			return "", err
		}
		mappingArg = string(b)
	}
	var created string
	err := tx.QueryRow(ctx, insertCustomEvalConfigQuery,
		uuid.NewString(), projectID, templateID, tag.CustomEvalName, mappingArg, tag.Model,
	).Scan(&created)
	if errors.Is(err, pgx.ErrNoRows) {
		err = tx.QueryRow(ctx, selectCustomEvalConfigByNameQuery, projectID, tag.CustomEvalName).Scan(&created)
	}
	if err != nil {
		return "", err
	}
	existing[tag.CustomEvalName] = created
	return created, nil
}
