package models

// WalkTexts reads the names and the texts in data, one valid JSON value, in order and in one
// pass, and builds nothing for the other values. in is what is known of the value: name gets
// it with each name in an object and returns it for the value of that name. A text is at
// data[start:end], and decoded is what it says, which can be a part of data.
func WalkTexts[In any](data []byte, in In, name func(in In, decoded []byte) In, text func(in In, decoded []byte, start, end int)) {
	walkTexts(data, 0, in, name, text)
}

func walkTexts[In any](data []byte, pos int, in In, name func(In, []byte) In, text func(In, []byte, int, int)) int {
	pos = skipJSONWS(data, pos)
	if pos >= len(data) {
		return pos
	}
	switch data[pos] {
	case '"':
		end := skipJSONString(data, pos)
		text(in, jsonKeyName(data[pos:end]), pos, end)
		return end
	case '[':
		for pos = skipJSONWS(data, pos+1); pos < len(data) && data[pos] != ']'; pos = nextJSONMember(data, pos) {
			pos = walkTexts(data, pos, in, name, text)
		}
		return pos + 1
	case '{':
		for pos = skipJSONWS(data, pos+1); pos < len(data) && data[pos] != '}'; pos = nextJSONMember(data, pos) {
			end := skipJSONString(data, pos)
			of := name(in, jsonKeyName(data[pos:end]))
			pos = walkTexts(data, jsonMemberValue(data, end), of, name, text)
		}
		return pos + 1
	}
	return skipJSONValue(data, pos)
}
