package providers

// DocumentsAnswerSchemas reports whether p sends its requests to an API whose own pages
// say that it takes a JSON Schema for the answer. False is any other address, such as a
// server of one's own or an unknown one with OpenAI's API: nobody says what that does
// with a schema.
func DocumentsAnswerSchemas(p Provider) bool {
	documented, ok := p.(interface{ DocumentsAnswerSchemas() bool })
	return ok && documented.DocumentsAnswerSchemas()
}
