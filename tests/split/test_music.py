import asyncio
import errno
import json
import shutil
import struct
import subprocess
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
import wave
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from comfy_split import dedicated, job_progress, music, stems, storage, voice
from comfy_split.media_server import output_rows
from scripts import prepare_music
from tests.split.support import remote_mock, volume_mocks


class MusicTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(storage.MOUNTS, models=str(self.root)))
        self.enterContext(patch.multiple(storage, JOBS=self.root / "jobs", STATE=self.root / "state",
                                         OUTPUT=self.root / "outputs"))
        self.volumes = volume_mocks("models", "output", "data")
        self.messages = remote_mock([])
        resources = SimpleNamespace(put=remote_mock()), SimpleNamespace(get_many=self.messages), self.volumes
        self.enterContext(patch.object(dedicated, "modal_resources", return_value=resources))
        for model, name in music.PACKAGES.items():
            for filename in music.YUE_FILES if model == "yue2" else ("",):
                path = self.root / "audio.cpp" / name / filename
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"fixture")

    async def test_cpu_transcription_retains_times_distinguishes_silence_and_failure(self):
        self.enterContext(patch.dict(storage.MOUNTS, input=str(self.root)))
        (self.root / "voice").mkdir()
        (self.root / "voice" / voice.WEIGHTS["haas"][1]).write_bytes(b"GGUF")
        with wave.open(str(self.root / "clip.wav"), "wb") as wav:
            wav.setparams((1, 2, 16000, 0, "NONE", ""))
            wav.writeframes(bytes(32000))
        args = voice.normalize_request("transcribe_speech", {"filename": "clip.wav"})[0]
        token = {"text": "はい", "start": 0.16, "end": 0.56}
        line = {"text": "はい", "segments": [token], "tokens": [token]}
        silence = {"text": "", "segments": [], "tokens": []}

        async def cli(*cmd, stdout, stderr, **kwargs):
            self.assertEqual(cmd[cmd.index("--device")+1], "cpu")
            self.assertEqual(cmd[cmd.index("--transcript-mode")+1], "verbatim")
            self.assertIn("--timestamps", cmd)
            stdout.write(json.dumps(dict(data, stop=stop, file="private")).encode())
            stdout.flush()
            stderr.write(b"diagnostic")
            return SimpleNamespace(returncode=code, wait=AsyncMock())

        self.enterContext(patch.object(asyncio, "create_subprocess_exec", side_effect=cli))
        for data, stop, code in [(line, "complete", 0), (silence, "complete", 0), (silence, "complete", 1),
                                 (line, "model_limit", 0), (dict(line, tokens=[]), "complete", 0)]:
            spec = {"id": str(uuid4()), "voice": args}
            result = await voice.voice_worker_cpu(spec)
            if code or stop != "complete" or (data["text"] and not data["tokens"]):
                self.assertEqual(result["status"], "failed")
            else:
                self.assertEqual(result["status"], "completed", result)
                self.assertEqual(result["history"]["outputs"], {})
                self.assertEqual(job_progress.snapshot(dict(spec, **result))["transcript"], data)
        self.volumes["output"].commit.aio.assert_not_awaited()

    def test_transcript_uses_pauses_without_moving_continuous_speech_or_token_ends(self):
        self.enterContext(patch.dict(storage.MOUNTS, input=str(self.root)))
        with wave.open(str(self.root / "clip.wav"), "wb") as wav:
            wav.setparams((1, 2, 16000, 0, "NONE", ""))
            sound = struct.pack("<h", 8000) * 8000
            wav.writeframes(bytes(3200) + sound + bytes(9600) + sound)
        words = [dict(text=text, start=start, end=end) for text, start, end in
                 [("ほら", 0.32, 0.64), ("今", 1.12, 1.24), ("夜", 1.24, 1.36)]]
        path = self.root / "text.json"
        path.write_text(json.dumps(dict(text="ほら今夜", stop="complete", tokens=words,
                                        segments=[dict(text="ほら今夜", start=0.32, end=1.36)])))
        result = voice.transcript(path, "clip.wav")
        self.assertEqual(result["segments"][0]["start"], 0.1)
        self.assertEqual([t["start"] for t in result["tokens"]], [0.1, 0.9, 1.24])
        self.assertEqual([t["end"] for t in result["tokens"]], [t["end"] for t in words])

    def test_transcript_aligns_zero_duration_leading_token_with_segment(self):
        path = self.root / "text.json"
        tokens = [dict(text=text, start=start, end=end) for text, start, end in
                  [("明", 1.2, 1.2), ("日", 1.2, 1.44), ("。", 1.44, 1.44)]]
        path.write_text(json.dumps(dict(text="明日。", stop="complete", tokens=tokens,
                                        segments=[dict(text="明日。", start=1.2, end=1.44)])))
        with patch.object(voice, "speech_onsets", return_value=[0.95]):
            result = voice.transcript(path, "clip.wav")
        self.assertEqual(result["segments"][0]["start"], 0.95)
        self.assertEqual(result["tokens"], [dict(tokens[0], start=0.95), *tokens[1:]])

    def cpu_speech(self):
        self.enterContext(patch.dict(storage.MOUNTS, input=str(self.root)))
        self.enterContext(patch.object(storage, "VOICES", self.root / "data/voices"))
        (self.root / "voice").mkdir()
        (self.root / "voice" / voice.WEIGHTS["irodori_cpu"][1]).write_bytes(b"GGUF")
        ref = self.root / "ref.wav"
        ref.write_bytes(b"first")
        args = voice.normalize_request("synthesize_speech", {"device": "CPU", "text": "今夜", "duration": 2.5,
                                                            "voice_ref": ref.name})[0]
        return ref, args

    async def test_create_speaker_only_publishes_a_complete_reusable_input(self):
        from tests.split.support import speaker

        ref, _ = self.cpu_speech()
        self.volumes.update(volume_mocks("input"))
        with wave.open(str(ref), "wb") as wav:
            wav.setparams((1, 2, 16000, 0, "NONE", ""))
            wav.writeframes(bytes(32000))
        args, device, _ = voice.normalize_request("create_speaker", {"voice_ref": ref.name})
        self.assertEqual(device, "CPU")
        voice.check_inputs(args)

        async def cli(*cmd, **kwargs):
            self.assertEqual(cmd[:3], ("irodori-cpu", "voice", str(ref.resolve())))
            self.assertEqual(cmd[4], "--model")
            Path(cmd[3]).write_bytes(payload)
            return SimpleNamespace(returncode=0, wait=AsyncMock())

        runner = self.enterContext(patch.object(asyncio, "create_subprocess_exec", side_effect=cli))
        payload = b"GGUF-incomplete"
        bad = await voice.voice_worker_cpu({"id": str(uuid4()), "voice": args})
        self.assertEqual(bad["status"], "failed", bad)
        self.assertFalse(list(self.root.glob("*.voice.gguf")))
        self.volumes["input"].commit.aio.assert_not_awaited()

        payload = speaker()
        spec = {"id": str(uuid4()), "voice": args, "backend": "voice"}
        result = await voice.voice_worker_cpu(spec)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["history"]["outputs"], {})
        name = job_progress.snapshot(dict(spec, **result))["speaker_file"]
        self.assertTrue(name.endswith(".voice.gguf"))
        self.assertEqual((self.root / name).read_bytes(), payload)
        self.volumes["input"].commit.aio.assert_awaited_once()
        self.volumes["output"].commit.aio.assert_not_awaited()
        ref.unlink()
        self.assertEqual(await voice.voice_worker_cpu(spec), result)
        self.assertEqual(runner.await_count, 2)
        speech = dict(task="synthesize_speech", device="CPU", voice_ref=name, text="テスト", duration=2)
        voice.check_inputs(speech)
        cmd = voice.command(speech, self.root, self.root / "out.wav")
        self.assertEqual(cmd[cmd.index("--voice") + 1], str((self.root / name).resolve()))

    async def test_cpu_speaker_persists_until_reference_changes_or_disappears(self):
        ref, args = self.cpu_speech()

        async def cli(*cmd, **kwargs):
            if cmd[:2] == ("irodori-cpu", "voice"):
                Path(cmd[3]).write_bytes(b"speaker")
            else:
                self.assertEqual(cmd[:2], ("irodori-cpu", "say"))
                self.assertEqual(cmd[cmd.index("--seconds")+1], "2.5")
                self.assertEqual(Path(cmd[cmd.index("--voice")+1]).read_bytes(), b"speaker")
                with wave.open(cmd[cmd.index("-o")+1], "wb") as wav:
                    wav.setparams((1, 2, 16000, 0, "NONE", ""))
                    wav.writeframes(bytes(80032))
            return SimpleNamespace(returncode=0, wait=AsyncMock())

        runner = self.enterContext(patch.object(asyncio, "create_subprocess_exec", side_effect=cli))
        for line, data in (("今夜", b"first"), ("明日", b"first"), ("来週", b"second")):
            ref.write_bytes(data)
            result = await voice.voice_worker_cpu({"id": str(uuid4()), "voice": dict(args, text=line)})
            self.assertEqual(result["status"], "completed", result)
            self.assertEqual(result["history"]["duration_seconds"], 2.501)
            job = dict(id="cpu", backend="voice", **result)
            self.assertEqual(job_progress.snapshot(job)["model"], "Irodori-TTS v5 Small MF")
        self.assertEqual([c.args[1] for c in runner.await_args_list], ["voice", "say", "say", "voice", "say"])
        ref.unlink()
        with self.assertRaisesRegex(ValueError, "not found"):
            voice.command(args, self.root, self.root / "out.wav")

    async def test_cpu_speaker_creation_can_be_interrupted_and_reports_stderr(self):
        ref, args = self.cpu_speech()
        child = SimpleNamespace(returncode=None, pid=123, wait=AsyncMock())

        async def encode(*cmd, stderr, start_new_session, **kwargs):
            self.assertEqual(cmd[:2], ("irodori-cpu", "voice"))
            self.assertTrue(start_new_session)
            Path(cmd[3]).write_bytes(b"partial")
            stderr.write(b"speaker encoder failed")
            return child

        runner = self.enterContext(patch.object(asyncio, "create_subprocess_exec", side_effect=encode))
        self.messages.aio.return_value = [{"type": "interrupt"}]
        with patch.object(dedicated.os, "killpg") as kill:
            result = await voice.voice_worker_cpu({"id": str(uuid4()), "voice": args})
            self.assertEqual(result["status"], "cancelled", result)
            kill.assert_called_once_with(child.pid, dedicated.signal.SIGKILL)
            child.wait.assert_awaited_once()
        child.returncode = 1
        self.messages.aio.return_value = []
        result = await voice.voice_worker_cpu({"id": str(uuid4()), "voice": args})
        self.assertEqual(result["status"], "failed")
        self.assertIn("speaker encoder failed", result["error"])
        self.assertEqual(runner.await_count, 2)
        self.assertFalse(list(storage.VOICES.iterdir()))
        self.volumes["output"].commit.aio.assert_not_called()

    def test_speech_without_a_reference_does_not_load_a_speaker(self):
        self.cpu_speech()
        (self.root / "voice" / Path(voice.WEIGHTS["irodori_gpu"][1]).name).write_bytes(b"GGUF")
        for device in ("CPU", "L4", "L40S"):
            request = {"text": "話者は自動", "duration": 2, "device": device}
            args, _, _ = voice.normalize_request("synthesize_speech", request)
            self.assertNotIn("voice_ref", args)
            voice.check_inputs(args)
            cmd = voice.command(args, self.root, self.root / "out.wav")
            self.assertEqual(cmd[cmd.index("--text") + 1], request["text"])
            self.assertNotIn("--voice-ref", cmd)
            if device == "CPU":
                self.assertEqual(cmd[cmd.index("--voice") + 1], "none")
            else:
                self.assertEqual(cmd[cmd.index("--task") + 1], "tts")
            with self.assertRaises(ValueError):
                voice.normalize_request("synthesize_speech", dict(request, voice_ref=""))
        with self.assertRaises(ValueError):
            voice.normalize_request("convert_voice", {"filename": "source.wav"})

    def test_speech_preserves_text_for_both_clis(self):
        ref, _ = self.cpu_speech()
        (self.root / "voice" / Path(voice.WEIGHTS["irodori_gpu"][1]).name).write_bytes(b"GGUF")
        for text in ("すご～い！", "①駅に着く。", "………", " [Ａ]㍿ "):
            for device in ("L4", "CPU"):
                with self.subTest(text=text, device=device):
                    request = {"text": text, "duration": 2, "voice_ref": ref.name, "device": device}
                    args, _, _ = voice.normalize_request("synthesize_speech", request)
                    with dedicated.cli_steps(voice.command(args, self.root, self.root / "out.wav")) as steps:
                        for cmd, _ in steps:
                            if cmd[:2] == ["irodori-cpu", "voice"]:
                                Path(cmd[3]).write_bytes(b"speaker")
                    self.assertEqual(cmd[cmd.index("--text") + 1], text)

    def test_gpu_speech_splits_at_sentences_and_joins_one_wav_with_total_duration(self):
        output = self.root / "voice.wav"
        text = "一つ目です。二つ目です。三つ目です。四つ目です。"
        lines = []
        for cmd, _ in voice.gpu_speech_steps(["tts"], text, 60, output):
            lines.append(cmd[cmd.index("--text") + 1])
            seconds = float(cmd[-1].split("=")[1])
            with wave.open(cmd[cmd.index("--out") + 1], "wb") as wav:
                wav.setparams((1, 2, 48000, 0, "NONE", ""))
                wav.writeframes(bytes(int(96000 * seconds)))
        self.assertEqual(lines, ["一つ目です。", "二つ目です。", "三つ目です。", "四つ目です。"])
        with wave.open(str(output)) as wav:
            self.assertEqual(wav.getnframes(), 60 * 48000)
        tagged = f"<slow>{text}</slow>"
        self.assertIn(tagged, voice.gpu_speech_steps(["tts"], tagged, 60, output))

    def test_gpu_speech_keeps_continuations_and_symbols_with_their_sentence(self):
        output = self.root / "voice.wav"
        for duration, expected in [
            (24, ["彼女は笑って「もう帰るの？」と聞いた。", "私は少し迷って答えた。"]),
            (24, ["いつものようにYahoo!ニュースを読んでいた。"]),
            (24, ["少し驚いた彼は本当に?と聞いた。"]),
            (30, ['"最初です。" ', '"次です。"']),
            (30, ["'最初です。' ", "'次です。'"]),
            (30, ['＂最初です。＂ ', '＂次です。＂']),
            (30, ["'最初です。'", "'次です。'と言った。"]),
            (30, ["彼は'はい'と言った。", "'いいえ'とも言った。"]),
            (30, ["彼は＇はい＇と言った。", "＇いいえ＇とも言った。"]),
            (30, ["彼は＂はい＂と言った。", "＂いいえ＂とも言った。"]),
            (30, ["'a'。", "'b'と言った。"]),
            (30, ["彼は'はい'と言った。", "'Don't'と答えた。"]),
            (30, ["'a'。", "'Don't'と言った。"]),
            (45, ["'最初です。'", "次の話です。", "'最後は笑顔です'。"]),
            (30, ['＂本当に？＂と聞いた。']),
            (30, ['最初です。', '"次です。"']),
            (30, ['"最初です。"', '"次です。"']),
            (30, ['"27"のモニターが欲しい。" ', '次の文です。']),
            (30, ['＂この画面は27＂です。＂', '彼は＂はい＂と言った。']),
            (30, ['＂画面は27＂です。＂', '次は32＂です。']),
            (24.1234, ['＂この画面は27＂です。＂', '次の話です。＂閉じ忘れです。']),
            (45, ['＂この画面は27＂です。＂', '次の話です。', '＂最後です。＂と答えた。']),
            (30, ['27＂のモニターを買った。', '＂いいえ＂とも言った。']),
            (30, ["'身長は6'です。'", "彼は'はい'と言った。"]),
            (30, ["＇身長は6＇です。＇", "彼は＇はい＇と言った。"]),
            (45, ['27"のモニターを買った。 ', '"いいね。" ', '次の文です。']),
            (30, ['27"のモニターを買った。', '"いいね。"と言われた。']),
            (30, ['番号は"27"です。', '"次です。"']),
            (45, ['"はい。"', '27"の画面です。', '"いいえ"とも言った。']),
            (30, ["'2024'は年です。", "'いいえ'とも言った。"]),
            (30, ["＇2024＇は年です。", "＇いいえ＇とも言った。"]),
            (30, ["＂2024＂は年です。", "＂いいえ＂とも言った。"]),
            (30, ['"レベル5"です。', '"レベル6"です。']),
            (30, ['議題は"第1"です。', '"第2"は明日です。']),
            (30, ['"合計は10"です。', '"残りは3"です。']),
            (30, ["'James' bookです。'", "彼は'レベル5'と言った。"]),
            # Both possessives can be read as quotes. Keep the original cuts
            # rather than letting the last two marks reassign the first closer.
            (45, ["'James' bookです。'", "dogs' foodです。'", "'90sの曲です。'"]),
            (30, ["dogs' foodです。", "''90sの曲です。'"]),
            (45, ["彼は'はい'と言った。", "'いいえ'とも言った。", "'はい'です。"]),
            (30, ["'A4'の紙です。", "'A3'もあります。"]),
            (30, ["＂Ａ４＂の紙です。", "＂Ａ３＂もあります。"]),
            (30, ["He said 'yes' and smiled。", "'いいえ'とも言った。"]),
            (30, ["He said ＇yes＇ and smiled。", "＇いいえ＇とも言った。"]),
            (30, ["'James' in Englishです。", "'いいえ'とも言った。"]),
            (30, ["Don't worry。", "'大丈夫。'って言った。"]),
            (30, ['彼は" はい"と答えた。', '"次です。"と言った。']),
            (30, ['"はい "と答えた。', '"次です。"と言った。']),
            (30, ['レベル5"最高！"と叫んだ。', '次の文です。']),
            (45, ['2024"春が来た。"と言った。', '"次です。"と言った。']),
            (30, ["'Guns N' Rosesが好きです。'", "次は映画の話です。"]),
            (30, ["'Guns N' Rosesが好きです。'", "次は'映画'の話です。"]),
            (30, ["'Guns N' Rosesが好きです。'", "次はdogs' foodです。"]),
            (30, ["dogs' foodです。", "'James' bookです。'"]),
            (45, ["dogs' foodです。", "'はい。'", "次はdogs' foodです。"]),
            (30, ["'a'です。", "'Guns N' Rosesが好きです。'"]),
            (30, ["＇Guns N＇ Rosesが好きです。＇", "次はdogs＇ foodです。"]),
            (30, ["dogs＇ foodです。", "＇James＇ bookです。＇"]),
            (45, ["dogs＇ foodです。", "＇はい。＇", "次はdogs＇ foodです。"]),
            (30, ["＇a＇です。", "＇Guns N＇ Rosesが好きです。＇"]),
            (30, ["'James'の本です。'", "次の話です。"]),
            (30, ["'James'の本です。'", "次は'映画'の話です。"]),
            (30, ["'O'Neilの曲です。'", "彼は'はい'と言った。"]),
            (30, ["'rock 'n' rollが好きです。'", "次の話です。"]),
            (30, ["'rock 'n' rollが好きです。'", "彼は'はい'と言った。"]),
            (30, ["'James' bookです。'", "彼は'95年生まれです。"]),
            (30, ["'身長は6'です。'", "彼は'95年生まれです。"]),
            (30, ["'90sが好き。80sも好き。'", "彼は'95年生まれです。"]),
            (30, ["＇James＇ bookです。＇", "彼は＇９５年生まれです。"]),
            (30, ["次の話です。", "'95年の曲です。"]),
            (30, ["'James' bookです。'", "彼はrock 'n rollが好きです。"]),
            (30, ["'身長は6'です。'", "彼はп'ятьと言った。"]),
            (30, ["'James' bookです。'", "看板はА'Б'と書いてある。"]),
            (30, ["次の話です。", "'90sの曲です。"]),
            (30, ["'90sの曲です。", "'いいえ'とも言った。"]),
            (30, ["次の話です。", "＇90sの曲です。"]),
            (30, ["＇90sの曲です。", "＇いいえ＇とも言った。"]),
            (45, ["彼は'はい'と言った。", "'90sの曲です。", "'いいえ'とも言った。"]),
            (30, ["'最高です。'", "90sの音楽が流れた。"]),
            (30, ["彼は＇いいね。＇", "90sの話です。"]),
            (30, ["'身長は6'です。'", "90sの曲です。"]),
            (30, ["'最初です。\n'", "90sの曲です。"]),
            (30, ["彼は'80s'と言った。", "'いいえ'とも言った。"]),
            (45, ["彼は'80sが好きです。", "毎日聴きます。'", "彼女は'はい'と言った。"]),
            (45, ["彼は＇８０ｓが好きです。", "毎日聴きます。\n＇", "９０ｓの話です。"]),
            (45, ["彼は'はい'と言った。", "'いいえ'とも言った。", "最後は'閉じ忘れです。"]),
            (45, ["'はい。'", "はい。'", "身長は6'です。"]),
            (45, ["'a'です。", "はい。'", "番号は'27'です。"]),
            (30, ["Ｉｔ＇ｓ　ｆｉｎｅ。", "＇次です。＇と言った。"]),
            (30, ["Café's menuです。", "'次です。'と言った。"]),
            (45, ["Café's menuです。", "'次です。'", "彼女が喜んだ。"]),
            (30, ["彼は答えた。", "'Don't worry。'って言った。"]),
            (45, ['"文頭です。', '文末です。"と答えた。', '"次です。"と言った。']),
            (45, ['27"のモニターを買った。', '"いいね。"', '次の話です。']),
            (45, ['"この画面は27"です。"', '次の話です。', '"最後です。"と答えた。']),
            (30, ['"今日の会議は午後からです。"', '明日の会議は朝からです。']),
            (30, ['"本当に？"と聞いた。']),
            (30, ['"やった！"って言った。']),
            (30, ['"本当ですか？"', 'とても嬉しいです。']),
            (30, ["少し驚いた彼は本当に？と聞いた。", "私は答えた。"]),
            (30, ["やった！って言った。", "次は誰？"]),
            (30, ["本当ですか？", "明日また来ます。"]),
            (30, ["本当ですか？", "とても嬉しいです。"]),
            (30, ["元気ですか？", "ところで明日は暇ですか。"]),
            (30, ["やった！", "とうとう完成した。"]),
            (30, ["準備はいい？", "とにかく始めよう。"]),
            (30, ["終わった！", "とりあえず休もう。"]),
            (30, ["本当に？という声がした。"]),
            (30, ["本当に？と、彼は聞いた。"]),
            (24, ["明日は冷え込む見込みです。", "-5度まで下がる地域もあります。"]),
            (24, ["お菓子をご紹介します。", "￥500の焼き菓子と紅茶です。"]),
            (24, ["予想値を示します。", "±.5度の誤差があります。"]),
            (24, ["（期間限定です。）♪ ", "-＄.50の値引きです。"]),
            (24, ["予報は次のとおりです。", "（−5度まで下がります。）"]),
            (30, ["あ" * 93 + "できました！♪♪"]),
            (55, ["（" + "あ" * 98 + "。）"]),
            (30, ["♪♪。最初の文です！♪♪ ", "「次の文です。」"]),
            (24.1234, ["「帰る？」 ", "「もう少しいるよ。」"]),
            (60, ["あ" * 90 + "。", "い" * 9 + "。"]),
        ]:
            with self.subTest(text=expected):
                lines, seconds = [], []
                commands = voice.gpu_speech_steps(["tts"], "".join(expected), duration, output)
                with dedicated.cli_steps(commands) as steps:
                    for cmd, _ in steps:
                        lines.append(cmd[cmd.index("--text") + 1])
                        seconds.append(float(cmd[-1].split("=")[1]))
                        with wave.open(cmd[cmd.index("--out") + 1], "wb") as wav:
                            wav.setparams((1, 2, 48000, 0, "NONE", ""))
                            wav.writeframes(bytes(2))
                self.assertEqual(lines, expected)
                self.assertAlmostEqual(sum(seconds), duration)
                if duration == 60:
                    self.assertEqual(seconds, [54.059, 5.941])

    def test_speech_text_byte_budget(self):
        for text in (
            "が" * 333 + "a", "漢" * 333 + "a", "a" * 1000, "🫠" * 250, "㍿" * 83 + "abcd",
            "[" + "Ａ" * 332 + "]aa", "㍿Ａ" * 66 + "a" * 10, "Ǖ\u0323" * 142 + "a" * 6,
        ):
            for device in ("L4", "CPU"):
                with self.subTest(prefix=text[:2], device=device):
                    request = {"text": text, "duration": 60, "voice_ref": "ref.wav", "device": device}
                    args, _, _ = voice.normalize_request("synthesize_speech", request)
                    self.assertEqual(args["text"], text)
                    with self.assertRaisesRegex(ValueError, "1000 UTF-8 bytes"):
                        voice.normalize_request("synthesize_speech", dict(request, text=text + "a"))

    async def test_voice_gpu_interruption_and_failure_never_publish_partial_audio(self):
        ref, _ = self.cpu_speech()
        for model in ("irodori_gpu", "miocodec"):
            (self.root / "voice" / Path(voice.WEIGHTS[model][1]).name).write_bytes(b"GGUF")
        for task, fields in [("synthesize_speech", {"text": "朝です。夜です。", "duration": 30}),
                             ("convert_voice", {"filename": ref.name})]:
            args = voice.normalize_request(task, dict(fields, voice_ref=ref.name))[0]
            for outcome in ("cancelled", "failed"):
                step = AsyncMock(return_value=False)
                if outcome == "failed":
                    step.side_effect = RuntimeError("decoder failed")
                with patch.object(dedicated, "_run_step", step):
                    result = await music.music_worker_l4({"id": str(uuid4()), "backend": "voice", "voice": args})
                self.assertEqual(result["status"], outcome, result)
                step.assert_awaited_once()
        self.volumes["output"].commit.aio.assert_not_called()

    def voice_script(self):
        import runpy
        from unittest.mock import MagicMock

        modal = MagicMock()
        modal.App.return_value.local_entrypoint.return_value = lambda fn: fn
        with patch.dict(sys.modules, modal=modal):
            script = runpy.run_module("scripts.voice")
        request = json.dumps({"text": "はい", "voice_ref": "ref.wav", "duration": 1})
        script["workers"]["L4"].remote.return_value = (1, {})
        modal.Queue.ephemeral.return_value.__enter__.return_value.get.return_value = b"audio"
        return script, request

    def test_voice_script_rejects_missing_parent_and_dangling_link_before_inference(self):
        script, request = self.voice_script()
        dangling = self.root / "dangling.wav"
        dangling.symlink_to(self.root / "missing.wav")
        for out, error in [(self.root / "missing" / "out.wav", NotADirectoryError), (dangling, FileExistsError)]:
            with self.assertRaises(error):
                script["main"]("synthesize_speech", request, str(out))
        script["prepare_gpu"].remote.assert_not_called()
        script["workers"]["L4"].remote.assert_not_called()

    def test_voice_script_saves_without_hard_links(self):
        script, request = self.voice_script()
        out = self.root / "out.wav"
        with patch("os.link", side_effect=OSError(errno.ENOTSUP, "No hard links")):
            script["main"]("synthesize_speech", request, str(out))
        self.assertEqual(out.read_bytes(), b"audio")

    def test_voice_script_does_not_follow_a_substituted_result_link(self):
        script, request = self.voice_script()
        out, other = self.root / "out.wav", self.root / "other.wav"
        other.write_bytes(b"original")
        (self.root / "result").symlink_to(other)
        with patch.object(tempfile, "TemporaryDirectory") as folder:
            folder.return_value.__enter__.return_value = str(self.root)
            script["main"]("synthesize_speech", request, str(out))
        self.assertEqual(other.read_bytes(), b"original")
        self.assertEqual(out.read_bytes(), b"audio")

    def test_voice_script_cleans_up_only_its_own_incomplete_output(self):
        script, request = self.voice_script()
        out = self.root / "out.wav"

        def interrupted(path, mode):
            file = Path(path).open(mode)
            file.write(b"partial")
            self.enterContext(patch.object(file, "write", side_effect=KeyboardInterrupt))
            return file

        with patch("builtins.open", interrupted), self.assertRaises(KeyboardInterrupt):
            script["main"]("synthesize_speech", request, str(out))
        self.assertFalse(out.exists())

        def competing_write(timeout):
            out.write_bytes(b"other")
            return b"audio"

        script["modal"].Queue.ephemeral.return_value.__enter__.return_value.get.side_effect = competing_write
        with self.assertRaises(FileExistsError):
            script["main"]("synthesize_speech", request, str(out))
        self.assertEqual(out.read_bytes(), b"other")

    async def test_cli_contract_and_durable_output(self):
        spawn = asyncio.create_subprocess_exec
        calls = []

        async def cli(*args, **kwargs):
            calls.append(args)
            return await spawn(sys.executable, "-c",
                "import struct,wave,sys;w=wave.open(sys.argv[1],'wb');w.setparams((2,2,48000,0,'NONE',''));"
                "w.writeframes(struct.pack('<hh',0,-32768)+bytes(4*478)+struct.pack('<hh',16384,0));w.close()", args[args.index("--out") + 1], **kwargs)

        self.enterContext(patch.object(asyncio, "create_subprocess_exec", side_effect=cli))
        for model, expected in (("ace_music", "lyrics=歌詞"), ("yue2", "semantic_max_tokens=750"),
                                ("ace_step", "ace_step.dit_model_path=acestep-v15-xl-turbo"),
                                ("stable_audio", "--duration-seconds")):
            args = {"prompt": "jazz", "model": model, "seed": 1}
            if model != "stable_audio":
                args["lyrics"] = "歌詞"
            spec = {"id": str(uuid4()), "music": music.normalize_request(args)[0]}
            result = await music.music_worker_l4(spec)
            self.assertEqual(result["status"], "completed", result)
            self.assertIn(expected, calls[-1])
            self.assertEqual(calls[-1][calls[-1].index("--out-format") + 1], "pcm16")
            self.assertEqual(result["history"]["waveform"], {"duration": .01, "peaks": [1] + [0]*158 + [.5]})
            self.assertEqual(result, await music.music_worker_l4(spec))
            entry = result["history"]["outputs"]["1"]["audio"][0]
            self.assertTrue((storage.OUTPUT / entry["subfolder"] / entry["filename"]).is_file())
        self.assertEqual(len(calls), 4)

    @unittest.skipUnless(shutil.which("ffmpeg"), "requires ffmpeg")
    async def test_voice_conversion_accepts_sixty_seconds_and_rejects_long_mp3(self):
        self.enterContext(patch.dict(storage.MOUNTS, input=str(self.root)))
        self.enterContext(patch.object(storage, "TEMP_ARCHIVE", self.root / "temp"))
        for seconds in (60, 1800):
            cmd = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono",
                   "-t", str(seconds), str(self.root / f"{seconds}.mp3")]
            await asyncio.to_thread(subprocess.run, cmd, check=True)
        args = dict(task="convert_voice", filename="60.mp3", voice_ref="60.mp3")
        prepared = await voice.prepare_inputs(args, self.volumes["output"])
        for name in prepared["staged"].values():
            self.assertEqual(stems.frames(storage.TEMP_ARCHIVE / "voice" / name), 60 * 44100)
        with self.assertRaisesRegex(ValueError, "filename must be 0.5 to 60 seconds"):
            await voice.prepare_inputs(dict(args, filename="1800.mp3"), self.volumes["output"])
        self.volumes["output"].commit.aio.assert_awaited_once()

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires ffmpeg")
    def test_stem_input_conversion_preserves_track_length(self):
        for ext in ("wav", "m4a"):
            name = "song." + ext
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "sine=duration=1:sample_rate=48000", str(self.root / name)], check=True)
            self.assertEqual(stems.convert(self.root, name, self.root / (ext + ".wav")), 44100)
        (self.root / "bad.wav").write_bytes(b"not audio")
        with self.assertRaises(ValueError):
            stems.convert(self.root, "bad.wav", self.root / "prepared.wav")

    async def test_separation_publishes_all_aligned_parts_in_stable_order_or_none(self):
        stage = storage.OUTPUT / ".split-temp" / "stems"
        stage.mkdir(parents=True)
        with wave.open(str(stage / "in.wav"), "wb") as audio:
            audio.setparams((2, 2, 44100, 0, "NONE", ""))
            audio.writeframes(struct.pack("<hh", 120, 120) + bytes(4*440))
        expected = {
            "bs_roformer": ["vocals", "instrumental"],
            "htdemucs": ["vocals", "drums", "bass", "other"],
            "htdemucs_6stems": ["vocals", "drums", "bass", "other", "guitar", "piano"],
        }

        async def separate(*cmd, **kwargs):
            self.assertEqual(cmd[cmd.index("--task")+1], "sep")
            self.assertEqual(cmd[cmd.index("--family")+1], model)
            self.assertEqual(cmd[cmd.index("--out-format")+1], "pcm16")
            for name in reversed(names):
                shutil.copyfile(cmd[cmd.index("--audio")+1], Path(cmd[cmd.index("--out-dir")+1]) / (name+".wav"))
            return SimpleNamespace(returncode=0, wait=AsyncMock())

        cli = self.enterContext(patch.object(asyncio, "create_subprocess_exec", side_effect=separate))
        for model, names in expected.items():
            (self.root / "audio.cpp" / Path(stems.WEIGHTS[model]).name).write_bytes(b"GGUFfixture")
            spec = {"id": str(uuid4()), "backend": "stems", "stems": {"model": model, "wav": "in.wav", "frames": 441}}
            result = await music.music_worker_l4(spec)
            self.assertEqual(result["status"], "completed", result)
            rows = output_rows({"backend": "stems", **result})
            self.assertEqual([(r["index"], r["part"]) for r in rows], list(enumerate(names)))
            for row in rows:
                self.assertEqual(stems.frames(storage.OUTPUT / row["subfolder"] / row["filename"]), 441)
            self.assertEqual(await music.music_worker_l4(spec), result)
        self.assertEqual(cli.await_count, 3)
        self.volumes["output"].commit.aio.reset_mock()
        spec["id"] = str(uuid4())
        spec["stems"]["frames"] = 440
        self.assertEqual((await music.music_worker_l40s(spec))["status"], "failed")
        spec["id"] = str(uuid4())
        spec["stems"]["frames"] = 441
        names = names[:-1]
        self.assertEqual((await music.music_worker_l4(spec))["status"], "failed")
        self.volumes["output"].commit.aio.assert_not_awaited()

    def test_external_sidecars_and_reused_weights_are_checked_before_dispatch(self):
        for model, files in music.DIRECTORY_FILES.items():
            base = self.root / "audio.cpp"
            (base / music.PACKAGES[model]).unlink()
            directory = base / model
            for name in files:
                file = directory / name
                file.parent.mkdir(parents=True, exist_ok=True)
                if name == "model.safetensors":
                    shared = self.root / "existing.safetensors"
                    shared.write_bytes(b"shared")
                    file.symlink_to(shared)
                else:
                    file.write_bytes(b"fixture")
            expected = directory / music.PACKAGES[model] if model in ("ace_music", "ace_step") else directory
            self.assertEqual(music.package(model, self.root), expected)
            (directory / files[-1]).unlink()
            with self.assertRaisesRegex(ValueError, "not found"):
                music.package(model, self.root)

    def test_xl_planner_config_only_drops_identical_tokens(self):
        path = self.root / "tokenizer_config.json"
        (self.root / "tokenizer.json").write_text('{"added_tokens":[{"id":7,"content":"music"}]}')
        config = {"pad_token": "pad", "added_tokens_decoder": {"7": {"content": "music"}}}
        prepare_music.compact_planner_config(path, config.copy())
        self.assertEqual(json.loads(path.read_text()), {"pad_token": "pad"})
        config["added_tokens_decoder"]["7"]["content"] = "other"
        with self.assertRaisesRegex(ValueError, "Conflicting"):
            prepare_music.compact_planner_config(path, config)

    def test_xl_conversion_checks_logical_names_shapes_and_precision(self):
        layout = [("lm_weights/norm.weight", [2], 30, 0),
                  ("vae_weights/decoder.block.0.res_unit1.snake2.alpha", [1, 2, 1], 30, 32),
                  ("vae_weights/encoder.block.1.conv1.weight_v", [1, 2, 1], 30, 64)]
        vector = {"shape": [2], "dtype": "BF16", "data_offsets": [0, 4]}
        sources = {"lm_weights": {"model.norm.weight": vector},
                   "vae_weights": {"decoder.layers.1.layers.2.layers.2.alpha": vector,
                                   "encoder.layers.2.layers.4.weight_v": {**vector, "shape": [1, 2, 1]}}}
        self.assertEqual(len(prepare_music.xl_plan(layout, sources)), 3)
        for change in ({"shape": [1, 2]}, {"dtype": "F16"}, {"data_offsets": [0, 2]}):
            with self.assertRaises(ValueError):
                prepare_music.xl_plan(layout[:1], {"lm_weights": {"model.norm.weight": {**vector, **change}}})

    def test_xl_q8_blocks_have_independent_scales_and_signed_rounding(self):
        # BF16 values 127, -127, 0.5, -0.5, then zeros and an all-zero second block.
        chunk = struct.pack("<4H", 0x42fe, 0xc2fe, 0x3f00, 0xbf00) + bytes(120)
        self.assertEqual(prepare_music.encode_bf16(chunk, 8),
                         struct.pack("<e4b", 1, 127, -127, 1, -1) + bytes(62))
        self.assertEqual(prepare_music.encode_bf16(chunk, 30), chunk)

    def test_short_yue2_request_caps_minimum_at_token_budget(self):
        args = music.normalize_request({"model": "yue2", "prompt": "pop", "lyrics": "hi", "duration": 1})[0]
        cmd = music.command(args, self.root, "song.wav")
        self.assertIn("semantic_min_tokens=25", cmd)
        self.assertIn("semantic_max_tokens=25", cmd)

    async def test_cancel_and_failure_do_not_publish(self):
        spec = {"id": str(uuid4()), "music": music.normalize_request({"prompt": "test"})[0]}
        child = SimpleNamespace(returncode=None, pid=123, wait=AsyncMock())
        self.messages.aio.return_value = [{"type": "interrupt"}]
        with patch.object(asyncio, "create_subprocess_exec", return_value=child), patch.object(dedicated.os, "killpg") as kill:
            self.assertEqual((await music.music_worker_l40s(spec))["status"], "cancelled")
            kill.assert_called_once_with(123, dedicated.signal.SIGKILL)
            child.wait.assert_awaited_once()
            spec["id"] = str(uuid4())
            child.returncode = 1
            self.assertEqual((await music.music_worker_l4(spec))["status"], "failed")
        self.volumes["output"].commit.aio.assert_not_called()

    def test_incompatible_parameters_and_incomplete_package(self):
        for change in ({"model": "stable_audio", "lyrics": "x"}, {"model": "yue2"}, {"gpu": "H100"},
                       {"duration": 0}, {"bpm": 120}, {"seed": False}, {"out": "/tmp/file"}):
            with self.assertRaises(ValueError):
                music.normalize_request({"prompt": "song", **change})
        (self.root / "audio.cpp" / "yue2" / music.YUE_FILES[-1]).unlink()
        with self.assertRaises(ValueError):
            music.package("yue2", self.root)
