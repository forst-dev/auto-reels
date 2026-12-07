"""utils.py 기능/통합 테스트.  실행: python -m unittest test_utils -v
네트워크가 필요한 Edge-TTS, Whisper 테스트는 RUN_SLOW=1 일 때만 실행한다."""

import io
import json
import os
import shutil
import subprocess
import tempfile
import types
import unittest
from unittest import mock

import utils

CFG = dict(utils.DEFAULT_CONFIG)

def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _write(path, text):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)

SLOW = os.environ.get("RUN_SLOW") == "1"


def make_video(path, size="1080x1920", seconds=4, audio=True):
    args = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=size={size}:rate=30"]
    if audio:
        args += ["-f", "lavfi", "-i", "sine=frequency=440"]
    args += ["-t", str(seconds), "-c:v", "libx264", "-pix_fmt", "yuv420p"]
    args += ["-c:a", "aac"] if audio else ["-an"]
    subprocess.run(args + [path], check=True)


def make_audio(path, seconds=5):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=300",
                    "-t", str(seconds), path], check=True)


def make_template(drafts_dir, name, clip):
    """pyCapCut으로 플레이스홀더가 들어간 테스트용 CapCut 템플릿을 만든다."""
    import pycapcut as cc
    folder = cc.DraftFolder(drafts_dir)
    script = folder.create_draft(name, 1080, 1920)
    script.add_track(cc.TrackType.video).add_track(cc.TrackType.text, "title") \
        .add_track(cc.TrackType.text, "badge").add_track(cc.TrackType.text, "sub")
    script.add_segment(cc.VideoSegment(cc.VideoMaterial(clip), cc.trange("0s", "4s")))
    title = cc.TextSegment("{{TITLE}}", cc.trange("0s", "4s"),
                           style=cc.TextStyle(size=12, bold=True, color=(1.0, 0.8, 0.0)),
                           clip_settings=cc.ClipSettings(transform_y=0.7))
    title.add_animation(list(cc.TextIntro)[0])
    script.add_segment(title, "title")
    script.add_segment(cc.TextSegment("{{BADGE}}", cc.trange("0s", "2s"), style=cc.TextStyle(color=(1, 0, 0))), "badge")
    sub = cc.TextSegment("{{SUBTITLE}}", cc.trange("0s", "2s"), style=cc.TextStyle(size=9, color=(1, 1, 1)),
                         clip_settings=cc.ClipSettings(transform_y=-0.6))
    sub.add_animation(list(cc.TextIntro)[1])
    script.add_segment(sub, "sub")
    script.save()
    return os.path.join(drafts_dir, name)


SAMPLE_PLAN = {
    "title": "엑셀 단축키", "hook": "이거 모르면 손해", "badge": "3초 꿀팁", "cta": "저장하고 따라해 보세요",
    "scenes": [
        {"narration": "엑셀 단축키 세 가지만 알려드릴게요.", "subtitle": "엑셀 단축키 3가지", "duration_sec": 3},
        {"narration": "컨트롤 시프트 엘로 필터를 켭니다.", "subtitle": "Ctrl+Shift+L 필터", "duration_sec": 4},
        {"narration": "저장하고 따라해 보세요.", "subtitle": "저장 필수!", "duration_sec": 3},
    ],
}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.patches = [mock.patch.object(utils, name, os.path.join(self.tmp, folder)) for name, folder in
                        (("PROJECTS_DIR", "projects"), ("TEMPLATES_DIR", "templates"), ("OUTPUT_DIR", "output"))]
        for p in self.patches:
            p.start()
        utils.ensure_dirs()
        self.media = os.path.join(self.tmp, "media")
        os.makedirs(self.media)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)


class PlanTests(Base):
    def test_normalize_korean_keys(self):
        plan = utils.normalize_plan({"제목": "T", "장면": [{"나레이션": "a", "자막": "b", "길이": "3초"}], "엔딩 CTA": "c"})
        self.assertEqual(plan["title"], "T")
        self.assertEqual(plan["cta"], "c")
        self.assertEqual(plan["scenes"][0]["duration_sec"], 3.0)
        self.assertEqual(plan["script"], "a")

    def test_parse_text_with_scenes(self):
        text = "제목: 아침 루틴\n후킹: 5분이면 됩니다\n\n장면 1 - 알람 끄기\n나레이션: 알람을 끕니다\n자막: 기상!\n" \
               "구도: 클로즈업\n길이: 3초\n\n장면 2\n나레이션: 물 한 잔\n이어지는 문장\n자막: 물 마시기\nCTA: 팔로우"
        plan = utils.parse_plan_text(text)
        self.assertEqual(plan["title"], "아침 루틴")
        self.assertEqual(len(plan["scenes"]), 2)
        self.assertEqual(plan["scenes"][0]["visual"], "알람 끄기")
        self.assertEqual(plan["scenes"][0]["composition"], "클로즈업")
        self.assertIn("이어지는 문장", plan["scenes"][1]["narration"])

    def test_parse_plain_paragraphs_and_json(self):
        plan = utils.parse_plan_text("첫 문단입니다.\n\n둘째 문단입니다.")
        self.assertEqual(len(plan["scenes"]), 2)
        plan = utils.parse_plan_text(json.dumps({"plan": SAMPLE_PLAN}, ensure_ascii=False))
        self.assertEqual(plan["badge"], "3초 꿀팁")

    def test_gemini_mock(self):
        body = {"candidates": [{"content": {"parts": [{"text": json.dumps(SAMPLE_PLAN, ensure_ascii=False)}]}}]}

        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        with mock.patch.object(utils.urllib.request, "urlopen", return_value=Resp(json.dumps(body).encode())) as m:
            plan = utils.generate_plan_gemini(utils.EXAMPLE_INPUTS, "KEY", "gemini-2.5-flash")
        self.assertEqual(m.call_count, 1)
        req = m.call_args[0][0]
        self.assertIn("gemini-2.5-flash:generateContent", req.full_url)
        self.assertEqual(req.get_header("X-goog-api-key"), "KEY")
        self.assertEqual(len(plan["scenes"]), 3)
        with self.assertRaises(ValueError):
            utils.generate_plan_gemini(utils.EXAMPLE_INPUTS, "", "m")


class ProjectTests(Base):
    def test_lifecycle(self):
        p = utils.create_project("테스트", "import", {}, SAMPLE_PLAN)
        self.assertEqual(utils.load_project(p["id"])["status"]["plan"]["state"], "done")
        self.assertTrue(os.path.exists(os.path.join(utils.project_dir(p), "shooting_guide.md")))
        self.assertEqual(len(utils.list_projects("엑셀")), 1)
        self.assertEqual(len(utils.list_projects("없는검색어")), 0)
        utils.rename_project(p, "새 이름")
        self.assertEqual(utils.load_project(p["id"])["name"], "새 이름")
        self.assertEqual(utils.next_step(p), "촬영 영상")

    def test_corrupt_json_falls_back_to_backup(self):
        p = utils.create_project("백업", "import", {}, SAMPLE_PLAN)
        utils.save_project(p)
        with open(utils.project_json_path(p["id"]), "w") as f:
            f.write("{broken")
        self.assertEqual(utils.load_project(p["id"])["name"], "백업")

    def test_delete_keeps_sources(self):
        p = utils.create_project("삭제", "import", {}, SAMPLE_PLAN)
        clip = os.path.join(self.media, "c.mp4")
        make_video(clip, seconds=1)
        utils.add_videos(p, [clip], utils.VIDEO_TYPES[0], CFG)
        # 사용자가 무음 영상을 output 폴더에 저장한 경우에도 보존되어야 함
        os.makedirs(utils.output_dir(p))
        silent = os.path.join(utils.output_dir(p), "capcut_export.mp4")
        shutil.copy(clip, silent)
        old_export = os.path.join(utils.output_dir(p), "old_export.mp4")
        shutil.copy(clip, old_export)
        _write(os.path.join(utils.output_dir(p), "final_reel.mp4"), "generated")
        lookalikes = [os.path.join(utils.project_dir(p), n) for n in ("final_reel_user_copy.mp4", "user-notes.bak",
                                                                      "subtitles.srt")]
        for path in lookalikes:
            _write(path, "user")
        p["final"]["silent_video"] = silent
        utils.save_project(p)
        utils.delete_project(p, delete_generated=False)
        self.assertEqual(utils.list_projects(), [])
        self.assertTrue(os.path.isdir(utils.project_dir(p)))
        utils.delete_project(p, delete_generated=True)
        self.assertTrue(os.path.exists(clip))
        self.assertTrue(os.path.exists(silent))
        self.assertTrue(os.path.exists(old_export), "이전 무음 출력(사용자 파일)이 삭제됨")
        self.assertFalse(os.path.exists(os.path.join(utils.output_dir(p), "final_reel.mp4")))
        for path in lookalikes:
            self.assertTrue(os.path.exists(path), path)
        self.assertFalse(os.path.exists(os.path.join(utils.project_dir(p), "project.json")))


class MediaTests(Base):
    def test_add_videos_and_srt(self):
        p = utils.create_project("영상", "import", {}, SAMPLE_PLAN)
        clip = os.path.join(self.media, "v.mp4")
        make_video(clip, size="1920x1080", seconds=2)
        self.assertEqual(utils.add_videos(p, [clip, clip], "자료 화면", CFG), 1)
        self.assertEqual((p["videos"][0]["width"], p["videos"][0]["height"]), (1920, 1080))
        self.assertEqual(p["status"]["videos"]["state"], "done")
        srt = os.path.join(self.tmp, "a.srt")
        utils.write_srt([(0, 1.5, "안녕"), (1.5, 3.25, "두 번째\n줄")], srt)
        self.assertEqual(utils.read_srt(srt), [(0, 1.5, "안녕"), (1.5, 3.25, "두 번째\n줄")])

    def test_compose_final(self):
        p = utils.create_project("합성", "import", {}, SAMPLE_PLAN)
        silent = os.path.join(self.media, "silent.mp4")
        make_video(silent, size="720x1280", seconds=3, audio=False)
        narr = os.path.join(self.media, "n.mp3")
        make_audio(narr, 4)
        p["narration"].update({"audio_path": narr, "duration": 4})
        out = utils.compose_final(p, CFG, silent)
        info = utils.probe_media(out, CFG)
        self.assertEqual((info["width"], info["height"]), (1080, 1920))
        self.assertTrue(info["has_audio"])
        self.assertAlmostEqual(info["duration"], 4, delta=0.2)
        self.assertEqual(os.path.basename(out), "final_reel.mp4")
        # 무음 영상이 이미 최종 출력 경로에 있으면 덮어쓰지 않고 거부
        shutil.copy(silent, out)
        size = os.path.getsize(out)
        with self.assertRaises(ValueError):
            utils.compose_final(p, CFG, out)
        self.assertEqual(os.path.getsize(out), size)

    def test_tts_script_only_plan(self):
        p = utils.create_project("대본만", "import", {}, {"title": "t", "script": "첫 문장\n\n둘째 문장"})

        async def fake_tts(text, voice, rate, pitch, path):
            make_audio(path, 1)
        with mock.patch.object(utils, "_tts_save", fake_tts):
            audio, srt = utils.generate_tts(p, CFG, "ko-KR-SunHiNeural", 0, 0, 0.3)
        self.assertEqual([c[2] for c in utils.read_srt(srt)], ["첫 문장", "둘째 문장"])
        self.assertTrue(os.path.exists(audio))

    def test_compose_failure_keeps_project(self):
        p = utils.create_project("실패", "import", {}, SAMPLE_PLAN)
        with self.assertRaises(FileNotFoundError):
            utils.compose_final(p, CFG, os.path.join(self.media, "nope.mp4"))
        self.assertEqual(utils.load_project(p["id"])["final"]["output_path"], "")


class CapCutTests(Base):
    def setUp(self):
        super().setUp()
        self.drafts = os.path.join(self.tmp, "drafts")
        os.makedirs(self.drafts)
        self.clip1 = os.path.join(self.media, "clip1.mp4")
        self.clip2 = os.path.join(self.media, "clip2.mp4")
        make_video(self.clip1, seconds=4)
        make_video(self.clip2, size="1920x1080", seconds=6)
        tpl = make_template(self.drafts, "my_template", self.clip1)
        shutil.move(tpl, os.path.join(utils.TEMPLATES_DIR, "my_template"))
        self.cfg = dict(CFG, capcut_drafts_dir=self.drafts)

    def _project(self):
        p = utils.create_project("캡컷", "import", {}, SAMPLE_PLAN)
        utils.add_videos(p, [self.clip1, self.clip2], utils.VIDEO_TYPES[0], self.cfg)
        srt = os.path.join(utils.project_dir(p), "s.srt")
        utils.write_srt([(0, 2, "자막 하나"), (2, 4.5, "자막 둘"), (4.5, 7, "자막 셋")], srt)
        p["narration"].update({"method": "tts", "srt_path": srt, "duration": 7.0})
        return p

    def test_inspect(self):
        report = utils.inspect_template("my_template", self.cfg)
        self.assertIn("제목 플레이스홀더({{TITLE}}): 1개", report)
        self.assertIn("자막 플레이스홀더({{SUBTITLE}}): 1개", report)

    def test_create_draft(self):
        tpl_json = os.path.join(utils.TEMPLATES_DIR, "my_template", "draft_content.json")
        before = _read(tpl_json)
        p = self._project()
        path, missing = utils.create_capcut_draft(p, self.cfg, "my_template")
        self.assertEqual(missing, [])
        self.assertEqual(_read(tpl_json), before, "템플릿 원본이 수정됨")
        data = json.loads(_read(os.path.join(path, "draft_content.json")))
        texts = {m["id"]: json.loads(m["content"]) for m in data["materials"]["texts"]}
        tracks = {t["name"]: t for t in data["tracks"]}

        def seg_texts(name):
            return [texts[s["material_id"]]["text"] for s in tracks[name]["segments"]]

        self.assertEqual(seg_texts("title"), ["엑셀 단축키"])
        self.assertEqual(seg_texts("badge"), ["3초 꿀팁"])
        self.assertEqual(seg_texts("sub"), ["자막 하나", "자막 둘", "자막 셋"])
        subs = tracks["sub"]["segments"]
        self.assertEqual([s["target_timerange"]["start"] for s in subs], [0, 2000000, 4500000])
        self.assertEqual(len({s["id"] for s in subs}), 3)
        anim_refs = [s["extra_material_refs"] for s in subs]
        self.assertEqual(len({tuple(r) for r in anim_refs}), 3, "복제된 자막의 참조 머티리얼 ID가 겹침")
        # 원본 자막 스타일(색/크기) 유지
        style = [texts[s["material_id"]]["styles"][0] for s in subs]
        self.assertTrue(all(st["size"] == style[0]["size"] and st["fill"] == style[0]["fill"] for st in style))
        # 제목은 템플릿 전체 길이를 덮었으므로 새 전체 길이로 확장
        self.assertEqual(tracks["title"]["segments"][0]["target_timerange"]["duration"], 7000000)
        # 영상 2개가 순서대로 배치되고 나레이션 길이(7초)에 맞게 잘림
        video_track = next(t for t in data["tracks"] if t["type"] == "video")
        vids = {m["id"]: m for m in data["materials"]["videos"]}
        segs = video_track["segments"]
        self.assertEqual([os.path.basename(vids[s["material_id"]]["path"]) for s in segs], ["clip1.mp4", "clip2.mp4"])
        self.assertEqual(segs[1]["target_timerange"], {"start": 4000000, "duration": 3000000})
        self.assertEqual(data["duration"], 7000000)
        meta = json.loads(_read(os.path.join(path, "draft_meta_info.json")))
        self.assertEqual(meta["draft_name"], os.path.basename(path))
        self.assertEqual(p["status"]["capcut"]["state"], "done")

        # 재생성: 새 사본 요청 시 다른 이름, 덮어쓰기 시 현재(표시 중인) 초안 경로
        path2, _ = utils.create_capcut_draft(p, self.cfg, "my_template")
        self.assertNotEqual(path, path2)
        self.assertTrue(os.path.isdir(path))
        self.assertEqual(p["capcut"]["draft_path"], path2)
        path3, _ = utils.create_capcut_draft(p, self.cfg, "my_template", overwrite=True)
        self.assertEqual(path2, path3)
        self.assertEqual(len(os.listdir(self.drafts)), 2)

    def test_clone_text_template_copies_child_texts(self):
        script = types.SimpleNamespace(imported_materials={
            "text_templates": [{"id": "T", "text_info_resources": [{"text_material_id": "X"}]}],
            "texts": [{"id": "X", "content": "{}"}]})
        seg = types.SimpleNamespace(export_json=lambda: {
            "id": "s", "material_id": "T", "extra_material_refs": [], "target_timerange": {"start": 0, "duration": 1}})
        clone = utils._clone_segment(script, seg, True)
        tpl = next(t for t in script.imported_materials["text_templates"] if t["id"] == clone.material_id)
        child = tpl["text_info_resources"][0]["text_material_id"]
        self.assertNotEqual(child, "X")
        self.assertIn(child, [t["id"] for t in script.imported_materials["texts"]])

    def test_existing_foreign_draft_untouched(self):
        p = self._project()
        foreign = os.path.join(self.drafts, f"reels_{p['id']}")
        os.makedirs(foreign)
        _write(os.path.join(foreign, "keep.txt"), "user")
        path, _ = utils.create_capcut_draft(p, self.cfg, "my_template", overwrite=True)
        self.assertNotEqual(path, foreign)
        self.assertTrue(os.path.exists(os.path.join(foreign, "keep.txt")))

    def test_failure_leaves_no_partial_draft(self):
        p = self._project()
        p["videos"] = []
        with self.assertRaises(ValueError):
            utils.create_capcut_draft(p, self.cfg, "my_template")
        self.assertEqual(os.listdir(self.drafts), [])


@unittest.skipUnless(SLOW, "RUN_SLOW=1 일 때만 실행 (네트워크/모델 다운로드 필요)")
class SlowTests(Base):
    def test_tts_then_whisper_then_final(self):
        p = utils.create_project("TTS", "import", {}, SAMPLE_PLAN)
        audio, srt = utils.generate_tts(p, CFG, "ko-KR-SunHiNeural", 10, 0, 0.3)
        cues = utils.read_srt(srt)
        self.assertEqual([c[2] for c in cues], [s["subtitle"] for s in SAMPLE_PLAN["scenes"]])
        dur = utils.probe_media(audio, CFG)["duration"]
        self.assertAlmostEqual(cues[-1][1], dur, delta=0.3)

        rec = os.path.join(self.media, "recording.wav")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", audio, rec], check=True)
        srt2 = utils.transcribe_recording(p, CFG, rec, "tiny")
        self.assertTrue(utils.read_srt(srt2))
        self.assertEqual(p["narration"]["method"], "record")
        self.assertTrue(os.path.exists(rec))

        silent = os.path.join(self.media, "silent.mp4")
        make_video(silent, seconds=3, audio=False)
        out = utils.compose_final(p, CFG, silent)
        self.assertTrue(utils.probe_media(out, CFG)["has_audio"])


if __name__ == "__main__":
    unittest.main()
