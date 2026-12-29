"""Tests for services module."""

from unittest.mock import AsyncMock, patch

import pytest

from telegram_bot.services.file_service import FileService


class TestFileService:
    """Test the FileService class."""

    @pytest.mark.asyncio
    async def test_create_text_file(self):
        """Test creating a text file."""
        content = "test content"
        filename = "test.txt"

        with patch("telegram_bot.services.file_service.get_settings") as mock_settings:
            mock_settings.return_value.temp_dir = "/tmp"

            # Create a proper async context manager mock
            mock_file = AsyncMock()
            mock_context = AsyncMock()
            mock_context.__aenter__ = AsyncMock(return_value=mock_file)
            mock_context.__aexit__ = AsyncMock(return_value=None)

            with patch("aiofiles.open", return_value=mock_context):
                with patch("os.makedirs"):
                    with patch("os.path.join", return_value="/tmp/test.txt"):
                        result = await FileService.create_text_file(content, filename)

                assert result == "/tmp/test.txt"
                mock_file.write.assert_called_once_with(content)
