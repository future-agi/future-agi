package models

import "strings"

// IsDataURI reports whether uri is a data address, in capitals or not.
func IsDataURI(uri string) bool {
	return len(uri) >= 5 && strings.EqualFold(uri[:5], "data:")
}

// DataURI is the media type, without its parameters, and the base64 data of a data
// address: data:application/pdf;filename=a.pdf;base64,JVBERi0. The data is "" when the
// address is not in base64, or has a parameter that is not name=value.
// https://www.rfc-editor.org/rfc/rfc2397
func DataURI(uri string) (mediaType, data string) {
	if !IsDataURI(uri) {
		return "", ""
	}
	head, data, _ := strings.Cut(uri[5:], ",")
	mediaType, parameters, ok := strings.Cut(head, ";")
	if !ok {
		return "", ""
	}
	for {
		parameter, rest, more := strings.Cut(parameters, ";")
		if !more {
			break
		}
		if strings.Index(parameter, "=") < 1 {
			return mediaType, ""
		}
		parameters = rest
	}
	if !strings.EqualFold(parameters, "base64") {
		return mediaType, ""
	}
	return mediaType, data
}
