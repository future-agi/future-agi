package adapter

import (
	"encoding/json"
	"regexp"
	"strings"
	"unicode/utf8"

	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

const SkillReadPrefix = "fi.external.skill_read."

var skillNameGrammar = regexp.MustCompile(`^[a-z0-9]+(-[a-z0-9]+)*$`)

func validSkillName(name string) string {
	if len(name) > 64 || !skillNameGrammar.MatchString(name) || !strings.ContainsAny(name, "abcdefghijklmnopqrstuvwxyz") {
		return ""
	}
	return name
}

func skillFromPath(path string) string {
	if len(path) > 4096 || !utf8.ValidString(path) || strings.ContainsRune(path, 0) {
		return ""
	}
	parts := strings.Split(strings.ReplaceAll(path, `\`, "/"), "/")
	if last := parts[len(parts)-1]; last == "" || last == "." {
		return ""
	}
	segments := parts[:0]
	for _, part := range parts {
		switch part {
		case "..":
			return ""
		case "", ".":
		default:
			segments = append(segments, part)
		}
	}
	candidate, roots := "", 0
	for i := 0; i+2 < len(segments); i++ {
		if segments[i] != "skills" {
			continue
		}
		candidate = segments[i+1]
		if i > 0 && (segments[i-1] == ".claude" || segments[i-1] == ".agents") {
			return validSkillName(candidate)
		}
		roots++
	}
	if roots == 1 {
		return validSkillName(candidate)
	}
	return ""
}

func readString(attrs pcommon.Map, key string) string {
	if v, ok := attrs.Get(key); ok && v.Type() == pcommon.ValueTypeStr {
		return v.Str()
	}
	return ""
}

func firstArgument(args pcommon.Value, keys ...string) string {
	switch args.Type() {
	case pcommon.ValueTypeMap:
		for _, key := range keys {
			if v, ok := args.Map().Get(key); ok && v.Type() == pcommon.ValueTypeStr {
				return v.Str()
			}
		}
	case pcommon.ValueTypeStr:
		text := args.Str()
		if len(text) > 65536 || !utf8.ValidString(text) {
			return ""
		}
		var object map[string]json.RawMessage
		if json.Unmarshal([]byte(text), &object) != nil {
			return ""
		}
		for _, key := range keys {
			raw := object[key]
			var s string
			if len(raw) > 0 && raw[0] == '"' && json.Unmarshal(raw, &s) == nil {
				return s
			}
		}
	}
	return ""
}

func isSkillTool(name string) bool {
	return name == "Read" || name == "Skill" || name == "loadSkill"
}

// DeriveSkillRead mirrors Python adapter precedence and writes only unverified
// strings. Split skips all sender-supplied values in this namespace, regardless
// of type. Neither step changes the span shared with other exporters.
func DeriveSkillRead(span ptrace.Span, out map[string]string) {
	attrs := span.Attributes()
	tool := readString(attrs, "gen_ai.tool.name")
	if (!isSkillTool(tool) && !isSkillTool(span.Name())) || span.Name() == "skill.load" {
		return
	}
	code := span.Status().Code()
	if _, failed := attrs.Get("error.type"); failed || (code != ptrace.StatusCodeUnset && code != ptrace.StatusCodeOk) {
		return
	}
	langfuse, traceloop := false, false
	attrs.Range(func(k string, _ pcommon.Value) bool {
		if strings.HasPrefix(k, "langfuse.") && k != "langfuse.observation.skills_available" {
			langfuse = true
		}
		traceloop = traceloop || strings.HasPrefix(k, "traceloop.")
		return !langfuse
	})
	argKey := "gen_ai.tool.call.arguments"
	if langfuse {
		if !strings.EqualFold(readString(attrs, "langfuse.observation.type"), "tool") {
			return
		}
		// Absent, null or empty means DEFAULT; any other non-string level is refused,
		// the same rule as futureagi/tracer/utils/adapters/skill_reads.py.
		if level, ok := attrs.Get("langfuse.observation.level"); ok && level.Type() != pcommon.ValueTypeEmpty {
			if level.Type() != pcommon.ValueTypeStr {
				return
			}
			switch strings.ToUpper(level.Str()) {
			case "", "DEBUG", "DEFAULT", "WARNING":
			default:
				return
			}
		}
		result, ok := attrs.Get("langfuse.observation.output")
		if !ok || result.Type() == pcommon.ValueTypeEmpty || (result.Type() == pcommon.ValueTypeStr && strings.Trim(result.Str(), " \t\n\r") == "null") {
			return
		}
		tool, argKey = span.Name(), "langfuse.observation.input"
	} else {
		if traceloop {
			return
		}
		if !strings.EqualFold(readString(attrs, "gen_ai.operation.name"), "execute_tool") {
			kind := ""
			for _, k := range []string{"fi.span.kind", "gen_ai.span.kind", "llm.request.type", "openinference.span.kind"} {
				if kind = readString(attrs, k); kind != "" {
					break
				}
			}
			switch strings.ToLower(strings.TrimSpace(kind)) {
			case "tool", "execute_tool":
			default:
				return
			}
		}
	}
	args, ok := attrs.Get(argKey)
	if !ok || !isSkillTool(tool) {
		return
	}
	var name string
	if tool == "Read" {
		name = skillFromPath(firstArgument(args, "file_path", "path"))
	} else {
		value := firstArgument(args, "skill", "name")
		if strings.ContainsAny(value, `/\`) {
			name = skillFromPath(value)
		} else {
			name = validSkillName(value)
		}
	}
	if name != "" {
		out[SkillReadPrefix+"evidence"] = "agent_read_unverified"
		out[SkillReadPrefix+"name"] = name
		out[SkillReadPrefix+"tool"] = tool
	}
}
