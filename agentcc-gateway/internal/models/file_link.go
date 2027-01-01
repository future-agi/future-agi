package models

import (
	"bytes"
	"cmp"
	"encoding/json"
	"net/url"
	"path"
	"slices"
	"strings"
)

// FileLink is the address in the file_url of a file part, "" when it is none that a
// provider can fetch: a web address with a host. The gateway does not fetch it.
func FileLink(address string) string {
	address = strings.TrimSpace(address)
	u, err := url.Parse(address)
	if err != nil || u.Hostname() == "" || u.Scheme != "http" && u.Scheme != "https" {
		return ""
	}
	return address
}

// FileLinkMediaType is the media type of the file behind link, a PDF when nothing
// names one.
func FileLinkMediaType(format, filename, link string) string {
	return cmp.Or(namedFileType(format, filename, link), "application/pdf")
}

// namedFileType is the media type that a part with a link says, else what the name of
// the file or the path of the link ends in, else "".
func namedFileType(format, filename, link string) string {
	if format = strings.ToLower(strings.TrimSpace(format)); format != "" {
		return format
	}
	if media := extensionMediaType(filename); media != "" {
		return media
	}
	if u, err := url.Parse(strings.TrimSpace(link)); err == nil {
		if videoHost.MatchString(u.Hostname()) {
			return "video/mp4"
		}
		return extensionMediaType(u.Path)
	}
	return ""
}

// extensionMediaType is a list of its own because mime.TypeByExtension depends on the
// machine. It returns "" for an extension that is not known here.
func extensionMediaType(name string) string {
	switch strings.ToLower(path.Ext(strings.TrimSpace(name))) {
	case ".pdf":
		return "application/pdf"
	case ".txt", ".text", ".md", ".log":
		return "text/plain"
	case ".html", ".htm":
		return "text/html"
	case ".csv":
		return "text/csv"
	case ".xml":
		return "text/xml"
	case ".rtf":
		return "text/rtf"
	case ".json":
		return "application/json"
	case ".doc":
		return "application/msword"
	case ".docx":
		return "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
	case ".xls":
		return "application/vnd.ms-excel"
	case ".xlsx":
		return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
	case ".ppt":
		return "application/vnd.ms-powerpoint"
	case ".pptx":
		return "application/vnd.openxmlformats-officedocument.presentationml.presentation"
	case ".png":
		return "image/png"
	case ".jpg", ".jpeg":
		return "image/jpeg"
	case ".gif":
		return "image/gif"
	case ".webp":
		return "image/webp"
	case ".mp3":
		return "audio/mp3"
	case ".wav":
		return "audio/wav"
	case ".mp4":
		return "video/mp4"
	case ".mpeg", ".mpg":
		return "video/mpeg"
	case ".mov":
		return "video/mov"
	case ".webm":
		return "video/webm"
	}
	return ""
}

// HasFileLink reports whether a file part of messages has a file_url, for an adapter
// that has no place for one.
func HasFileLink(messages []Message) bool {
	return slices.ContainsFunc(messages, func(m Message) bool { return len(fileLinks(m)) > 0 })
}

// fileLinks is the file_url of each file part of m that has one, as it is written.
func fileLinks(m Message) (links []string) {
	if !bytes.Contains(m.Content, []byte("file_url")) { // most files are data, and long
		return nil
	}
	var parts []struct {
		Type string `json:"type"`
		File *struct {
			FileURL string `json:"file_url"`
		} `json:"file"`
	}
	if json.Unmarshal(m.Content, &parts) != nil {
		return nil
	}
	for _, part := range parts {
		if part.Type == "file" && part.File != nil && strings.TrimSpace(part.File.FileURL) != "" {
			links = append(links, part.File.FileURL)
		}
	}
	return links
}

// fileLinksLeft reports whether the translation for route, to Claude or to Gemini,
// leaves out a file_url of req: one that is no web address, or one in a message of
// which only the text is sent. The other routes send no file_url at all, or refuse it.
func fileLinksLeft(route ChatRoute, req *ChatCompletionRequest) bool {
	if route != RouteMessages && route != RouteMiniMax && route != RouteGemini {
		return false
	}
	leading := true // Gemini has a field for the system messages at the start
	for _, m := range req.Messages {
		system := m.Role == "system"
		leading = leading && system
		links := fileLinks(m)
		if len(links) == 0 {
			continue
		}
		textOnly := m.Role == "assistant" && len(m.ToolCalls) > 0 || system && (leading || route != RouteGemini)
		if textOnly || slices.ContainsFunc(links, func(link string) bool { return FileLink(link) == "" }) {
			return true
		}
	}
	return false
}
