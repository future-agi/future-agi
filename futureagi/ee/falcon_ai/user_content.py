"""The one join for a user message that carries precontent and media."""


def join_user_content(text, precontent_blocks=None, file_images=None):
    """Return the user content for ``text`` with precontent and media attached.

    Text-only precontent goes in front of the text and the result stays a
    string, so the evaluator client's per-message cap still sees it. Any media,
    or precontent that is not all text, makes the content a list ordered
    precontent, text, media.
    """
    precontent_blocks = precontent_blocks or []
    file_images = file_images or []
    if not (file_images or precontent_blocks):
        return text
    text_only = all(
        isinstance(b, dict)
        and b.get("type") == "text"
        and isinstance(b.get("text"), str)
        for b in precontent_blocks
    )
    if not file_images and text_only:
        return "\n\n".join(b["text"] for b in precontent_blocks) + "\n\n" + text
    return [*precontent_blocks, {"type": "text", "text": text}, *file_images]
