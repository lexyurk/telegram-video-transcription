"""Text helpers."""


def split_message(message: str, max_length: int = 4000) -> list[str]:
    """Split a long message on line boundaries, and lines that are too long on spaces."""
    if len(message) <= max_length:
        return [message]
    lines = []
    for line in message.split("\n"):
        while len(line) >= max_length:
            end = line.rfind(" ", 1, max_length) + 1 or max_length - 1
            lines.append(line[:end])
            line = line[end:]
        lines.append(line)
    chunks = []
    current_chunk = ""
    for line in lines:
        if len(current_chunk) + len(line) + 1 <= max_length:
            current_chunk += line + "\n"
        else:
            if current_chunk:
                chunks.append(current_chunk.rstrip())
            current_chunk = line + "\n"
    if current_chunk:
        chunks.append(current_chunk.rstrip())
    return chunks
