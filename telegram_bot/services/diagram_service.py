"""Diagram service for creating diagrams from transcripts using pure Python."""

import re
from typing import TYPE_CHECKING

from loguru import logger

from telegram_bot.services.ai_model import AIModel, create_ai_model
from telegram_bot.services.diagram_data_extractor import DiagramDataExtractor

if TYPE_CHECKING:
    from telegram_bot.services.python_diagram_generator import PythonDiagramGenerator


class DiagramService:
    """Service for creating diagrams from transcripts using Python-only generation."""

    def __init__(self, ai_model: AIModel | None = None) -> None:
        """Initialize the diagram service."""
        self.ai_model = ai_model or create_ai_model()

        # Plotting dependencies are only needed when a diagram is requested.
        self._python_generator: PythonDiagramGenerator | None = None
        self.data_extractor = DiagramDataExtractor(self.ai_model)

        logger.info("Diagram service initialized with Python-only generation")

    @property
    def python_generator(self) -> "PythonDiagramGenerator":
        """Create and retain the optional plotting stack on first use."""
        if self._python_generator is None:
            from telegram_bot.services.python_diagram_generator import (
                PythonDiagramGenerator,
            )

            self._python_generator = PythonDiagramGenerator()
        return self._python_generator

    @python_generator.setter
    def python_generator(self, generator: "PythonDiagramGenerator") -> None:
        self._python_generator = generator

    async def _create_python_diagram(
        self, transcript: str, custom_prompt: str | None = None
    ) -> str | None:
        """Create a diagram using Python-based generator."""
        try:
            # Clean transcript
            clean_transcript = self._remove_speaker_labels(transcript)
            logger.info(
                f"Creating Python diagram from transcript: {len(clean_transcript)} chars"
            )

            # Determine diagram type
            diagram_type = (
                await self.data_extractor.analyze_transcript_for_diagram_type(
                    clean_transcript
                )
            )
            logger.info(f"Selected diagram type: {diagram_type}")

            extractor = self.data_extractor
            generator = self.python_generator
            if diagram_type == "relationship":
                title = "Relationships"
                extract = extractor.extract_relationship_data
                draw = generator.create_relationship_diagram
            elif diagram_type == "timeline":
                title = "Timeline"
                extract = extractor.extract_timeline_data
                draw = generator.create_timeline_diagram
            elif diagram_type == "hierarchy":
                title = "Hierarchy"
                extract = extractor.extract_hierarchy_data
                draw = generator.create_hierarchy_diagram
            elif diagram_type == "chart":
                title = "Chart" if custom_prompt else "Data Chart"
                extract = extractor.extract_chart_data
                draw = generator.create_simple_chart
            else:
                title = "Process Flow"
                extract = extractor.extract_flowchart_data
                draw = generator.create_flowchart
            if custom_prompt:
                title += f": {custom_prompt[:30]}"

            data = await extract(clean_transcript, custom_prompt)
            # Flowcharts, relationships and charts are described by two values
            parts = data if isinstance(data, tuple) else (data,)
            return await draw(*parts, title)

        except Exception as e:
            logger.error(f"Error creating Python diagram: {e}", exc_info=True)
            return None

    def _remove_speaker_labels(self, text: str) -> str:
        """
        Remove speaker labels from transcript to avoid language confusion in AI.

        Args:
            text: Transcript with speaker labels

        Returns:
            Clean transcript without speaker labels
        """
        # Remove speaker labels like "Speaker 0:", "Серафима:", etc.
        lines = text.split("\n")
        cleaned_lines = []

        for line in lines:
            # Remove speaker labels at the beginning of lines
            cleaned_line = re.sub(r"^[^:]+:\s*", "", line.strip())
            if cleaned_line:  # Only add non-empty lines
                cleaned_lines.append(cleaned_line)

        return " ".join(cleaned_lines)

    async def create_diagram_from_transcript(
        self, transcript: str, custom_prompt: str | None = None
    ) -> str | None:
        """
        Create a diagram image from transcript using Python-only generation.

        Args:
            transcript: The transcript text to analyze
            custom_prompt: Optional custom prompt to guide diagram creation

        Returns:
            Path to the generated image file or None if failed
        """
        try:
            if not transcript.strip():
                logger.warning("Empty transcript provided for diagram generation")
                return None

            # Use Python-based diagram generator
            logger.info("Generating diagram with Python-only approach...")
            python_diagram_path = await self._create_python_diagram(
                transcript, custom_prompt
            )

            if python_diagram_path:
                logger.info(
                    f"Successfully created Python diagram: {python_diagram_path}"
                )
                return python_diagram_path
            else:
                logger.error("Python diagram generation failed")
                return None

        except Exception as e:
            logger.error(f"Error creating diagram from transcript: {e}", exc_info=True)
            return None
