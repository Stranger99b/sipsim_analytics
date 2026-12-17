import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
with patch.dict("os.environ", {"DEEPGRAM_API_KEY": "test", "SIPSIM_TOKEN": "test"}):
    from transcribe import parse_transcript


class TranscriptTests(unittest.TestCase):
    def test_stereo_orders_both_channels_on_the_same_timeline(self):
        text, phrases = parse_transcript({
            "channels": [{"alternatives": []}, {"alternatives": []}],
            "utterances": [
                {"channel": 0, "speaker": 0, "start": 1.001, "end": 2, "transcript": "Да."},
                {"channel": 1, "speaker": 0, "start": 1, "end": 1.5, "transcript": "Алло."},
            ],
        })
        self.assertEqual(text, "Алло. Да.")
        self.assertEqual([phrase["speaker"] for phrase in phrases], [1, 0])
        self.assertEqual([phrase["channel"] for phrase in phrases], [1, 0])

    def test_stereo_recovers_a_channel_without_utterances(self):
        text, phrases = parse_transcript({
            "channels": [
                {"alternatives": [{"transcript": "Да."}]},
                {"alternatives": [{"transcript": "Алло.", "words": [{"start": 0.5, "end": 1}]}]},
            ],
            "utterances": [
                {"channel": 0, "start": 2, "end": 3, "transcript": "Да."},
            ],
        })
        self.assertEqual(text, "Алло. Да.")
        self.assertEqual(phrases[0], {
            "speaker": 1, "channel": 1, "start": 0.5, "end": 1, "text": "Алло.",
        })

    def test_mono_preserves_diarization(self):
        text, phrases = parse_transcript({
            "channels": [{"alternatives": [{"transcript": "Алло."}]}],
            "utterances": [
                {"channel": 0, "speaker": 1, "start": 0, "end": 1, "transcript": "Алло."},
            ],
        })
        self.assertEqual(text, "Алло.")
        self.assertEqual(phrases, [{"speaker": 1, "start": 0, "end": 1, "text": "Алло."}])
