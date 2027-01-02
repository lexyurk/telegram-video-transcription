"""Summarization service for handling AI summarization."""

import re

from loguru import logger

from telegram_bot.services.ai_model import AIModel, create_ai_model


def _telegram_markdown(text: str) -> str:
    """Turn the model's Markdown into Telegram's, where bold is *text*.

    Only bold is kept. Every other character is shown as the model wrote it.
    """
    lines = []
    for line in text.strip().split("\n"):
        line = re.sub(r"^(\s*)[*•]\s+", r"\1- ", line)
        line = re.sub(r"^#+\s+(.*)$", lambda m: f"**{m[1].replace('**', '')}**", line)
        # Odd parts are inside ** **. Telegram allows no escapes there, so a part with
        # its own asterisk is not made bold. A bold part cannot follow a backslash.
        parts = re.split(r"(?<!\\)\*\*(.+?)\*\*", line)
        for i, part in enumerate(parts):
            if i % 2 and "*" not in part:
                parts[i] = f"*{part}*"
            else:
                parts[i] = re.sub(r"([_*`\[])", r"\\\1", part)
        lines.append("".join(parts))
    return "\n".join(lines)


class SummarizationService:
    """Service for creating summaries with action points using AI models."""

    def __init__(self, ai_model: AIModel | None = None) -> None:
        """Initialize the summarization service."""
        if ai_model is not None:
            self.ai_model = ai_model
        else:
            # Use module-level create_ai_model so tests can patch it via
            # telegram_bot.services.summarization_service.create_ai_model
            self.ai_model = create_ai_model()

    def _remove_speaker_labels(self, text: str) -> str:
        """
        Remove speaker labels from transcript to avoid language confusion in AI.

        Args:
            text: Transcript with speaker labels

        Returns:
            Clean transcript without speaker labels
        """
        import re

        # Only remove generic diarization labels like "Speaker 0:" or "Спикер 1:"
        # Preserve real name labels (e.g., "Alexey:") so ownership can be inferred.
        lines = text.split("\n")
        cleaned_lines = []

        for line in lines:
            # Remove only generic speaker labels
            cleaned_line = re.sub(r"^(?:Speaker|Спикер)\s*\d+\s*:\s*", "", line.strip())
            if cleaned_line:  # Only add non-empty lines
                cleaned_lines.append(cleaned_line)

        return " ".join(cleaned_lines)

    async def create_summary_with_action_points(
        self, transcript: str, recording_date: str | None = None
    ) -> str | None:
        """
        Create a summary with action points using AI.

        Args:
            transcript: The transcript text to summarize
            recording_date: Optional recording date string to include in summary

        Returns:
            Summary with action points or None if failed
        """
        try:
            if not transcript.strip():
                logger.warning("Empty transcript provided for summarization")
                return None

            # Remove speaker labels to avoid language confusion in AI
            clean_transcript = self._remove_speaker_labels(transcript)
            logger.info(
                f"Removed speaker labels for summarization. Original: {len(transcript)} chars, Clean: {len(clean_transcript)} chars"
            )

            # Build date header for summary if provided
            date_header = (
                f"**Recording Date: {recording_date}**\n\n" if recording_date else ""
            )

            # Improved prompt for cleaner markdown output and explicit AI task capture
            prompt = f"""Analyze this meeting transcript and create a focused summary with actionable insights.

LANGUAGE: Respond in the same language as the transcript.

ACCURACY: Use only what was said in the meeting. Do not add advice, tasks, owners or deadlines of your own. Leave out a section that has nothing to report.

FORMATTING: Use simple markdown - **bold** for headers, - for bullet points. Keep markdown balanced.

Structure your response as:

{date_header}**Executive Summary**
- 1-3 sentences summarizing outcomes and significance

**Key Points**
- What decisions were made and why
- Important insights or discoveries
- Problems identified and solutions proposed
- Questions that were left open

**Action Items**
- [Person/Role] will [specific action] by [timeframe if mentioned]
- Only tasks that someone took on, or was asked to do and did not refuse. Something a person could do, or will have time for, is not a task
- Include who is responsible for each action, and do not comment on missing deadlines
- Prioritize urgent items first

- Include explicit "task for AI" assignments: detect phrases that explicitly assign a "task for AI" (e.g., "task for artificial intelligence", "задача для ИИ"), extract the task as a concrete, actionable item, and assign to the speaker who said it unless a specific assignee is named; if named, use that person.
- Do not create a separate "Tasks for AI" section. Include such AI-related tasks under "Action Items" with clear assignees.

**Next Steps**
- Only follow-ups, dependencies or meetings that the speakers named, and that are not in the sections above

Focus on:
- WHY decisions were made, not just what was discussed
- Key insights that drive the actions
- Skip routine updates unless they impact decisions

Transcript (cleaned):
{clean_transcript}

Original transcript (with labels) for reference:
{transcript}"""

            summary = await self.ai_model.generate_text(prompt)

            if summary:
                sanitized_summary = _telegram_markdown(summary)
                logger.info(
                    f"Successfully created summary: {len(sanitized_summary)} characters"
                )
                return sanitized_summary
            else:
                logger.error("AI model returned empty summary")
                return None

        except Exception as e:
            logger.error(f"Error creating summary: {e}", exc_info=True)
            return None
