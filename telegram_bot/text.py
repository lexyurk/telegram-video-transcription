"""Text helpers shared by the bot and the Zoom backend."""


def split_message(message: str, max_length: int = 4000) -> list[str]:
    """Split a long message into chunks on line boundaries."""
    if len(message) <= max_length:
        return [message]
    chunks = []
    current_chunk = ""
    for line in message.split("\n"):
        if len(current_chunk) + len(line) + 1 <= max_length:
            current_chunk += line + "\n"
        else:
            if current_chunk:
                chunks.append(current_chunk.rstrip())
            current_chunk = line + "\n"
    if current_chunk:
        chunks.append(current_chunk.rstrip())
    return chunks
