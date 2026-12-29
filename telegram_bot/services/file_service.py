"""File service for handling file operations."""

import os

import aiofiles
from loguru import logger

from telegram_bot.config import get_settings


class FileService:
    """Service for handling file operations."""

    @staticmethod
    async def create_text_file(content: str, filename: str) -> str:
        """
        Create a text file with the given content.

        Args:
            content: Text content to write
            filename: Name of the file

        Returns:
            Path to the created file
        """
        # Create temp directory if it doesn't exist
        settings = get_settings()
        os.makedirs(settings.temp_dir, exist_ok=True)

        file_path = os.path.join(settings.temp_dir, filename)

        async with aiofiles.open(file_path, "w", encoding="utf-8") as f:
            await f.write(content)

        logger.info(f"Created text file: {file_path}")
        return file_path
