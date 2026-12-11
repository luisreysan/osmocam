"""Tests for truthful video output and preview configuration."""
import contextlib
import io
import unittest
from unittest.mock import AsyncMock, patch

import av
import osmocam


class VideoQualityTests(unittest.TestCase):
    """Exercise video diagnostics and preview options without camera hardware."""

    def test_native_frame_properties_reported_on_change(self):
        """Report actual decoded dimensions and pixel format only when they change."""
        output = osmocam.Outputs(False, 30)
        frame = av.VideoFrame(640, 480, 'yuv420p')
        with patch('osmocam.log') as log:
            output.on_frame(frame)
            output.on_frame(frame)
        log.assert_called_once_with('Decoded video: 640x480, pixel format yuv420p')

    def test_preview_quality_validation(self):
        """Reject JPEG quality outside 1 through 100 before starting a session."""
        for quality in ('0', '101'):
            with self.subTest(quality=quality), patch('sys.argv', ['osmocam.py', '--preview-quality', quality]), patch('osmocam.run', new_callable=AsyncMock), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                osmocam.main()

    def test_preview_quality_default(self):
        """Keep the existing preview quality when the option is omitted."""
        with patch('sys.argv', ['osmocam.py']), patch('osmocam.run', new_callable=AsyncMock) as run:
            osmocam.main()
        self.assertEqual(run.await_args.args[0].preview_quality, 80)
