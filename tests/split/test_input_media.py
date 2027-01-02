import hashlib
import io
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from aiohttp import web
from PIL import Image

from comfy_split.input_media import MAX, Transfers

class MediaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.t = Transfers(self.root, "a"*64)
        stream = io.BytesIO()
        Image.new("RGB", (8, 8)).save(stream, "PNG")
        self.png = stream.getvalue()

    def test_voice_upload_reuse_and_direct_cpu_synthesis(self):
        from comfy_split import production, storage, voice

        def string(value):
            return struct.pack("<Q", len(value)) + value

        def speaker(architecture=b"irodori-tts-voice", source=b"references", tensor=b"latent"):
            header = struct.pack("<4sIQQ", b"GGUF", 3, 1, 8 if source == b"references" else 4)
            for k, v in [(b"general.architecture", architecture), (b"irodori-tts-voice.source", source),
                         (b"irodori-tts-voice.codec_sha256", b"0"*64)]:
                header += string(k) + struct.pack("<I", 8) + string(v)
            header += string(b"speech.layout") + struct.pack("<II", 4, 2)
            if source == b"references":
                header += string(b"irodori-tts-voice.references.seconds") + struct.pack("<IIQf", 9, 6, 1, 1.0)
                header += string(b"irodori-tts-voice.references.sample_rates") + struct.pack("<IIQi", 9, 5, 1, 48000)
                header += string(b"irodori-tts-voice.normalized") + struct.pack("<I?", 7, True)
                header += string(b"irodori-tts-voice.lufs") + struct.pack("<If", 6, -16)
            header += string(tensor) + struct.pack("<IQQIQ", 2, 32, 24, 0, 0)
            return header + bytes(-len(header) % 32 + 32 * 24 * 4)

        self.enterContext(patch.dict(storage.MOUNTS, input=str(self.root)))
        (self.root / "voice").mkdir()
        (self.root / "voice" / voice.WEIGHTS["irodori_cpu"][1]).write_bytes(b"GGUF")
        data = speaker()
        self.t.apply("status", "actor.VOICE.GGUF")
        self.t.apply("part", data=data)
        saved = self.t.apply("finish", total=len(data))
        self.assertEqual(saved, self.t.apply("finish", total=len(data)))
        name = saved["filename"]
        self.assertTrue(name.endswith(".voice.gguf"))
        self.assertEqual((self.root / name).read_bytes(), data)
        (self.root / "ref.wav").touch()
        self.assertEqual([i["filename"] for i in production.production("list_inputs", {"kind":"speech"}, {})["items"]],
                         [name, "ref.wav"])
        self.assertEqual(production.production("list_inputs", {"kind":"audio"}, {})["total"], 1)
        request = dict(device="CPU", voice_ref=name, duration=1, text="こんにちは")
        args = voice.normalize_request("synthesize_speech", request)[0]
        voice.check_inputs(args)
        cmd = voice.command(args, self.root, self.root / "out.wav")
        self.assertEqual(cmd[:2], ["irodori-cpu", "say"])
        self.assertEqual(Path(cmd[cmd.index("--voice")+1]), (self.root / name).resolve())
        for task, payload in [("synthesize_speech", dict(request, device="L4")),
                              ("synthesize_speech", dict(request, voice_ref="../" + name)),
                              ("transcribe_speech", {"filename":name}),
                              ("convert_voice", {"filename":"ref.wav", "voice_ref":name})]:
            with self.assertRaises(ValueError):
                voice.normalize_request(task, payload)

        (self.root / name).write_bytes(speaker(source=b"embedding", tensor=b"speaker"))
        voice.check_inputs(args)
        (self.root / name).write_bytes(data[:50])
        with self.assertRaisesRegex(ValueError, "Irodori"):
            voice.check_inputs(args)
        with self.assertRaises(web.HTTPBadRequest):
            Transfers(self.root, "b"*64).apply("status", "model.gguf")
        for invalid in (self.png, data[:-1], speaker(b"irodori-tts"), speaker(source=b"embedding"),
                        data.replace(b"GGUF", b"RIFF")):
            with self.subTest(size=len(invalid)):
                transfer = Transfers(self.root, hashlib.sha256(invalid).hexdigest())
                transfer.apply("status", "bad.voice.gguf")
                transfer.apply("part", data=invalid)
                with self.assertRaises(web.HTTPBadRequest):
                    transfer.apply("finish", total=len(invalid))
        self.assertEqual(list(self.root.glob("*.gguf")), [self.root / name])

    def test_resume_replay_and_publish(self):
        self.t.apply("status", "photo.png")
        self.t.apply("part", data=self.png[:16])
        other = Transfers(self.root, self.t.id)
        self.assertEqual(other.apply("status", "photo.png")["next_offset"], 16)
        other.apply("part", data=self.png[:16])
        for offset, data in [(0,b"x"), (17,b"x"), (15,self.png[15:17])]:
            with self.assertRaises(web.HTTPConflict):
                other.apply("part", offset=offset, data=data)
        self.assertFalse(list(self.root.glob("*.png")))
        other.apply("part", offset=16, data=self.png[16:])
        with self.assertRaises(web.HTTPBadRequest):
            other.apply("finish", total=len(self.png)+1)
        receipt = other.apply("finish", total=len(self.png))
        self.assertEqual(other.apply("finish", total=len(self.png)), receipt)
        self.assertEqual((self.root/receipt["filename"]).read_bytes(), self.png)
        with self.assertRaises(web.HTTPConflict):
            other.apply("status","different.png")

    def test_mpo_upload_preserves_jpeg_with_auxiliary_image(self):
        stream = io.BytesIO()
        Image.new("RGB", (64, 48)).save(stream, "MPO", save_all=True,
                                        append_images=[Image.new("RGB", (8, 6), "white")])
        data = stream.getvalue()
        self.t.apply("status", "phone.jpg")
        self.t.apply("part", data=data)
        receipt = self.t.apply("finish", total=len(data))
        self.assertTrue(receipt["filename"].endswith(".jpg"))
        self.assertEqual((self.root / receipt["filename"]).read_bytes(), data)

    def test_interrupted_publication_is_recovered_and_name_collision_is_not_overwritten(self):
        self.t.apply("status", "probe.png")
        self.t.apply("part", data=self.png)
        dest = self.root / ("mcp-"+hashlib.sha256(self.png).hexdigest()+".png")
        dest.write_bytes(b"existing file")
        with self.assertRaises(web.HTTPConflict):
            self.t.apply("finish", total=len(self.png))
        self.assertEqual(dest.read_bytes(), b"existing file")
        dest.unlink()
        with patch("comfy_split.input_media.os.replace", side_effect=OSError("lost before rename")):
            with self.assertRaises(OSError):
                self.t.apply("status", "probe.png")
        self.assertEqual(dest.read_bytes(), self.png)
        receipt = Transfers(self.root, self.t.id).apply("status", "probe.png")
        self.assertTrue(receipt["complete"])
        self.assertFalse(dest.is_symlink())
        with self.assertRaises(web.HTTPConflict):
            self.t.apply("part", data=b"x")

    def test_bad_files_or_oversize_never_publish(self):
        self.t.apply("status","video.mp4")
        with self.assertRaises(web.HTTPBadRequest):
            self.t.apply("part",offset=MAX,data=b"x")
        self.t.apply("part",data=self.png)
        with self.assertRaises(web.HTTPBadRequest):
            self.t.apply("finish",total=len(self.png))
        self.assertFalse(list(self.root.glob("*.mp4")))
        with self.assertRaises(web.HTTPBadRequest):
            Transfers(self.root,"../bad")

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires ffmpeg")
    def test_audio_and_video_containers(self):
        for name,source in [("sample.wav","anullsrc=r=8000:cl=mono"),("sample.mp4","color=size=32x32")]:
            with self.subTest(name=name):
                path = self.root/name
                subprocess.run(["ffmpeg","-loglevel","error","-f","lavfi","-i",source,"-t","0.2",str(path)],check=True)
                data = path.read_bytes()
                t = Transfers(self.root,hashlib.sha256(data).hexdigest())
                t.apply("status",name)
                t.apply("part",data=data)
                receipt=t.apply("finish",total=len(data))
                self.assertEqual((self.root/receipt["filename"]).read_bytes(),data)
