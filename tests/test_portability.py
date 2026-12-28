import unittest,os
from pathlib import Path
from unittest.mock import patch
from voice_hermes.config import Config

class Portability(unittest.TestCase):
    @patch.dict(os.environ,{'HOME':str(Path.home())},clear=True)
    def test_public_defaults(self):
        c=Config.from_env()
        self.assertTrue(c.talk_only)
        self.assertFalse(c.talk_context or c.talk_prepare or c.live_trial)
        self.assertTrue(c.secure_cookie)
        self.assertEqual(c.repo,Path.home()/'.hermes'/'hermes-agent')
        self.assertEqual(c.state_dir,Path.home()/'.local'/'share'/'hermes-voice')
        self.assertEqual(c.host,'127.0.0.1')
    @patch.dict(os.environ,{'VOICE_HERMES_HOST':'0.0.0.0'},clear=True)
    def test_no_direct_exposure(self):
        with self.assertRaises(ValueError):Config.from_env()
    @patch.dict(os.environ,{'VOICE_HERMES_TALK_CONTEXT':'1','VOICE_HERMES_TTS_VOICE':'example-voice'},clear=True)
    def test_explicit_local_preferences(self):
        c=Config.from_env();self.assertEqual(c.tts_voice,'example-voice');self.assertTrue(c.talk_context)
