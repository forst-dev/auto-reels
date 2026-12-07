"""릴스 자동 제작기 - 기능별 처리 함수 (Gemini, 프로젝트, TTS, Whisper, FFmpeg, CapCut)."""

import asyncio
import copy
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
PROJECTS_DIR = os.path.join(APP_DIR, "projects")
TEMPLATES_DIR = os.path.join(APP_DIR, "templates")
OUTPUT_DIR = os.path.join(APP_DIR, "output")

STEPS = [
    ("plan", "기획"),
    ("videos", "촬영 영상"),
    ("narration", "나레이션"),
    ("capcut", "CapCut"),
    ("final", "최종 합성"),
]
STATUS_LABELS = {"pending": "대기", "done": "완료", "error": "실패"}

VIDEO_TYPES = ["손 촬영", "화면 녹화(PC)", "화면 녹화(스마트폰)", "자료 화면", "혼합 촬영"]
VIDEO_EXTS = (".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm")
AUDIO_EXTS = (".mp3", ".wav", ".m4a")

KOREAN_VOICES = [
    "ko-KR-SunHiNeural",
    "ko-KR-InJoonNeural",
    "ko-KR-HyunsuMultilingualNeural",
]
WHISPER_MODELS = ["tiny", "base", "small", "medium", "large", "turbo"]

EXAMPLE_INPUTS = {
    "topic": "직장인을 위한 엑셀 단축키 3가지",
    "target": "엑셀을 자주 쓰는 20~30대 사무직 직장인",
    "length": "30초",
    "shooting": "PC 화면 녹화 + 손 촬영 혼합",
    "style": "빠른 템포의 정보형, 친근한 말투",
}

DEFAULT_CONFIG = {
    "gemini_api_key": "",
    "gemini_model": "gemini-2.5-flash",
    "ffmpeg_path": "ffmpeg",
    "ffprobe_path": "ffprobe",
    "capcut_drafts_dir": "",
    "capcut_exe_path": "",
    "whisper_model": "small",
    "tts_voice": "ko-KR-SunHiNeural",
    "tts_rate": 0,
    "tts_pitch": 0,
    "tts_scene_gap": 0.3,
    "placeholder_title": "{{TITLE}}",
    "placeholder_badge": "{{BADGE}}",
    "placeholder_subtitle": "{{SUBTITLE}}",
    "video_track_index": 0,
    "fit_video_to_narration": True,
    "last_project": "",
}


# ---------------------------------------------------------------- JSON / 설정

def read_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def write_json_atomic(path, data):
    """임시 파일에 쓴 뒤 교체하여 저장 중 오류가 나도 기존 파일이 손상되지 않게 한다."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    if os.path.exists(path):
        shutil.copy2(path, path + ".bak")
    os.replace(tmp, path)


def default_capcut_drafts_dir():
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return os.path.join(local, "CapCut", "User Data", "Projects", "com.lveditor.draft")
    return ""


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    cfg["capcut_drafts_dir"] = default_capcut_drafts_dir()
    if os.path.exists(CONFIG_PATH):
        try:
            cfg.update(read_json(CONFIG_PATH))
        except (OSError, ValueError):
            pass
    return cfg


def gemini_api_key(cfg):
    """설정의 API 키, 없으면 환경 변수 GEMINI_API_KEY (환경 변수 값은 config.json에 저장하지 않음)."""
    return cfg.get("gemini_api_key") or os.environ.get("GEMINI_API_KEY", "")


def save_config(cfg):
    write_json_atomic(CONFIG_PATH, cfg)
    if os.path.exists(CONFIG_PATH + ".bak"):
        os.remove(CONFIG_PATH + ".bak")


def apply_tool_paths(cfg):
    """설정된 ffmpeg 폴더를 PATH에 추가한다(Whisper가 PATH의 ffmpeg를 사용)."""
    ff = cfg.get("ffmpeg_path") or "ffmpeg"
    folder = os.path.dirname(ff)
    if folder and os.path.isdir(folder) and folder not in os.environ.get("PATH", ""):
        os.environ["PATH"] = folder + os.pathsep + os.environ.get("PATH", "")


def ensure_dirs():
    for d in (PROJECTS_DIR, TEMPLATES_DIR, OUTPUT_DIR):
        os.makedirs(d, exist_ok=True)


# ---------------------------------------------------------------- 프로젝트 관리

def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def project_dir(project_or_id):
    pid = project_or_id["id"] if isinstance(project_or_id, dict) else project_or_id
    return os.path.join(PROJECTS_DIR, pid)


def project_json_path(pid):
    return os.path.join(project_dir(pid), "project.json")


def output_dir(project):
    return os.path.join(OUTPUT_DIR, project["id"])


def empty_project(name, source, inputs=None, plan=None):
    pid = datetime.now().strftime("%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:4]
    return {
        "id": pid,
        "name": name or pid,
        "source": source,  # "ai" | "import"
        "created_at": now_str(),
        "updated_at": now_str(),
        "inputs": inputs or {},
        "plan": normalize_plan(plan or {}),
        "videos": [],
        "narration": {"method": "", "audio_path": "", "srt_path": "", "source_audio": "",
                      "voice": "", "rate": 0, "pitch": 0, "duration": 0},
        "capcut": {"template": "", "draft_name": "", "draft_path": "", "created_by_app": False},
        "final": {"silent_video": "", "output_path": ""},
        "status": {key: {"state": "pending", "message": "", "updated_at": ""} for key, _ in STEPS},
    }


def create_project(name, source, inputs, plan):
    project = empty_project(name, source, inputs, plan)
    set_status(project, "plan", "done", "AI 생성" if source == "ai" else "외부 가져오기")
    save_project(project)
    save_shooting_guide(project)
    return project


def save_project(project):
    project["updated_at"] = now_str()
    write_json_atomic(project_json_path(project["id"]), project)


def load_project(pid):
    path = project_json_path(pid)
    try:
        data = read_json(path)
    except ValueError:
        bak = path + ".bak"
        if not os.path.exists(bak):
            raise
        data = read_json(bak)
    base = empty_project(data.get("name", pid), data.get("source", "import"))
    for key, value in base.items():
        if key not in data:
            data[key] = value
        elif isinstance(value, dict) and isinstance(data[key], dict):
            for k, v in value.items():
                data[key].setdefault(k, v)
    data["id"] = pid
    data["plan"] = normalize_plan(data.get("plan") or {})
    return data


def list_projects(query=""):
    """프로젝트 요약 목록 (최근 수정 순). query는 이름/제목/주제에서 검색."""
    result = []
    if not os.path.isdir(PROJECTS_DIR):
        return result
    q = query.strip().lower()
    for pid in os.listdir(PROJECTS_DIR):
        if not os.path.exists(project_json_path(pid)):
            continue
        try:
            p = load_project(pid)
        except (OSError, ValueError):
            continue
        haystack = " ".join([p["name"], p["plan"].get("title", ""), p["inputs"].get("topic", "")]).lower()
        if q and q not in haystack:
            continue
        done = sum(1 for k, _ in STEPS if p["status"][k]["state"] == "done")
        result.append({"id": pid, "name": p["name"], "source": p["source"],
                       "progress": f"{done}/{len(STEPS)}", "updated_at": p["updated_at"]})
    result.sort(key=lambda x: x["updated_at"], reverse=True)
    return result


def rename_project(project, new_name):
    new_name = new_name.strip()
    if not new_name:
        raise ValueError("프로젝트 이름이 비어 있습니다.")
    project["name"] = new_name
    save_project(project)


def set_status(project, step, state, message=""):
    project["status"][step] = {"state": state, "message": message, "updated_at": now_str()}


def next_step(project):
    for key, label in STEPS:
        if project["status"][key]["state"] != "done":
            return label
    return ""


def source_files(project):
    """사용자 원본 파일(삭제 금지)."""
    paths = [v["path"] for v in project.get("videos", [])]
    paths.append(project["narration"].get("source_audio", ""))
    paths.append(project["final"].get("silent_video", ""))
    return {os.path.normcase(os.path.abspath(p)) for p in paths if p}


def generated_files(project):
    """프로그램이 생성한 파일/폴더 목록 (존재하는 것만)."""
    items = []
    for d in (project_dir(project), output_dir(project)):
        if os.path.isdir(d):
            items.append(d)
    draft = project["capcut"].get("draft_path")
    if draft and project["capcut"].get("created_by_app") and os.path.isdir(draft):
        items.append(draft)
    return items


# 프로그램이 만드는 파일의 정확한 상대 경로 (프로젝트/출력 폴더 기준). 그 외 파일은 삭제하지 않는다.
GENERATED_FILE_RE = re.compile(
    r"project\.json(\.tmp|\.bak|\.deleted_\d+)?|shooting_guide\.md"
    r"|narration/narration_tts(\.tmp)?\.mp3|narration/tts_parts/scene_\d+\.mp3"
    r"|narration/subtitles\.srt(\.tmp)?|final_reel(\.tmp)?\.mp4")


def _remove_tree_except(folder, keep, only_generated=False):
    """folder 아래 파일을 삭제한다. keep(원본)은 남기고, only_generated면 프로그램이 만든 파일 이름만 삭제한다."""
    for root, dirs, files in os.walk(folder, topdown=False):
        for name in files:
            path = os.path.join(root, name)
            if os.path.normcase(os.path.abspath(path)) in keep:
                continue
            rel = os.path.relpath(path, folder).replace(os.sep, "/")
            if only_generated and not GENERATED_FILE_RE.fullmatch(rel):
                continue
            os.remove(path)
        for name in dirs:
            path = os.path.join(root, name)
            if not os.listdir(path):
                os.rmdir(path)
    if os.path.isdir(folder) and not os.listdir(folder):
        os.rmdir(folder)


def delete_project(project, delete_generated=False, delete_draft=False):
    """프로젝트 삭제. 사용자 원본 파일은 절대 삭제하지 않는다.

    delete_generated=False 이면 project.json 만 숨김 처리(이름 변경)하고 파일은 남긴다.
    """
    keep = source_files(project)
    pdir = project_dir(project)
    if not delete_generated:
        path = project_json_path(project["id"])
        if os.path.exists(path):
            os.replace(path, path + f".deleted_{int(time.time())}")
    else:
        for d in (pdir, output_dir(project)):
            if os.path.isdir(d):
                _remove_tree_except(d, keep, only_generated=True)
    draft = project["capcut"].get("draft_path")
    if delete_draft and draft and project["capcut"].get("created_by_app") and os.path.isdir(draft):
        _remove_tree_except(draft, keep)


# ---------------------------------------------------------------- 기획 데이터

SCENE_FIELDS = ["no", "narration", "subtitle", "visual", "method", "composition", "angle",
                "distance", "action", "props", "duration_sec"]
SCENE_LABELS = {
    "no": "번호", "narration": "나레이션", "subtitle": "자막", "visual": "화면 구성",
    "method": "촬영 방법", "composition": "구도", "angle": "각도", "distance": "거리",
    "action": "촬영 동작", "props": "소품", "duration_sec": "권장 길이(초)",
}
PLAN_LABELS = {"title": "제목", "hook": "후킹 문구", "badge": "핵심 배지", "cta": "엔딩 CTA", "script": "전체 대본"}

_ALIASES = {
    "title": ["title", "제목", "영상 제목", "영상제목"],
    "hook": ["hook", "후킹", "후킹 문구", "후킹문구", "훅"],
    "badge": ["badge", "배지", "핵심 배지", "핵심배지", "키워드"],
    "script": ["script", "대본", "전체 대본", "전체대본"],
    "cta": ["cta", "엔딩 cta", "엔딩", "엔딩cta"],
    "scenes": ["scenes", "장면", "장면들", "씬", "scene"],
    "no": ["no", "번호", "장면 번호", "scene_no", "index"],
    "narration": ["narration", "나레이션", "내레이션", "대사"],
    "subtitle": ["subtitle", "자막", "caption"],
    "visual": ["visual", "화면", "화면 구성", "화면구성"],
    "method": ["method", "촬영", "촬영 방법", "촬영방법", "shooting"],
    "composition": ["composition", "구도"],
    "angle": ["angle", "각도"],
    "distance": ["distance", "거리"],
    "action": ["action", "동작", "촬영 동작"],
    "props": ["props", "소품"],
    "duration_sec": ["duration_sec", "duration", "길이", "권장 길이", "권장 촬영 길이", "촬영 길이", "시간"],
}
_ALIAS_LOOKUP = {a.lower(): key for key, names in _ALIASES.items() for a in names}


def _canon(d):
    return {_ALIAS_LOOKUP.get(str(k).strip().lower(), k): v for k, v in d.items()} if isinstance(d, dict) else {}


def _to_text(v):
    if v is None:
        return ""
    if isinstance(v, list):
        return ", ".join(_to_text(x) for x in v)
    return str(v).strip()


def _to_seconds(v):
    if isinstance(v, (int, float)):
        return float(v)
    m = re.search(r"\d+(\.\d+)?", str(v or ""))
    return float(m.group()) if m else 0.0


def normalize_plan(data):
    """임의의 기획 dict(AI/외부)를 내부 기획 구조로 정규화한다."""
    if isinstance(data, dict) and isinstance(data.get("plan"), dict):
        data = data["plan"]
    d = _canon(data)
    scenes = []
    for i, raw in enumerate(d.get("scenes") or []):
        s = _canon(raw if isinstance(raw, dict) else {"narration": raw})
        scene = {f: _to_text(s.get(f)) for f in SCENE_FIELDS}
        scene["no"] = i + 1
        scene["duration_sec"] = _to_seconds(s.get("duration_sec"))
        scenes.append(scene)
    script = _to_text(d.get("script"))
    if not script and scenes:
        script = "\n".join(s["narration"] for s in scenes if s["narration"])
    return {
        "title": _to_text(d.get("title")),
        "hook": _to_text(d.get("hook")),
        "badge": _to_text(d.get("badge")),
        "script": script,
        "scenes": scenes,
        "cta": _to_text(d.get("cta")),
    }


_SCENE_HEADER = re.compile(r"^\s*(?:#+\s*)?(?:장면|씬|scene|컷|cut)\s*\d+", re.IGNORECASE)
_KV_LINE = re.compile(r"^\s*[-*•]?\s*([^:：]{1,15})\s*[:：]\s*(.*)$")


def parse_plan_text(text):
    """붙여넣은 기획 텍스트를 기획 구조로 변환한다. JSON이면 그대로 사용."""
    text = text.strip()
    if not text:
        raise ValueError("가져올 내용이 비어 있습니다.")
    if text[0] in "{[":
        data = json.loads(text)
        if isinstance(data, list):
            data = {"scenes": data}
        return normalize_plan(data)

    top, scenes, current, last_key = {}, [], None, None
    for line in text.splitlines():
        if _SCENE_HEADER.match(line):
            current = {}
            scenes.append(current)
            rest = _SCENE_HEADER.sub("", line).strip(" -:：.)")
            if rest:
                current["visual"] = rest
            last_key = None
            continue
        m = _KV_LINE.match(line)
        key = _ALIAS_LOOKUP.get(m.group(1).strip().lower()) if m else None
        target = current if current is not None else top
        if key and key != "scenes":
            target[key] = m.group(2).strip()
            last_key = key
        elif line.strip() and last_key:
            target[last_key] = (target.get(last_key, "") + "\n" + line.strip()).strip()
    if not scenes:
        body = top.get("script") or text
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n", body) if p.strip()]
        if not top.get("script") and len(paragraphs) > 1 and _KV_LINE.match(paragraphs[0].splitlines()[0]):
            paragraphs = paragraphs[1:]
        scenes = [{"narration": p, "subtitle": p.splitlines()[0][:30]} for p in paragraphs]
        top.setdefault("script", body)
    top["scenes"] = scenes
    return normalize_plan(top)


def load_plan_file(path):
    with open(path, "r", encoding="utf-8-sig") as f:
        return parse_plan_text(f.read())


# ---------------------------------------------------------------- Gemini

_STR = {"type": "STRING"}
PLAN_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "title": _STR, "hook": _STR, "badge": _STR, "script": _STR, "cta": _STR,
        "scenes": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "narration": _STR, "subtitle": _STR, "visual": _STR, "method": _STR,
                    "composition": _STR, "angle": _STR, "distance": _STR, "action": _STR,
                    "props": _STR, "duration_sec": {"type": "NUMBER"},
                },
                "required": ["narration", "subtitle", "visual", "method", "composition", "angle",
                             "distance", "action", "props", "duration_sec"],
            },
        },
    },
    "required": ["title", "hook", "badge", "script", "scenes", "cta"],
}


def build_gemini_prompt(inputs):
    return f"""당신은 인스타그램 릴스 기획 전문가입니다. 아래 조건으로 세로형(9:16) 릴스 기획안을 한국어로 작성하세요.

- 콘텐츠 주제: {inputs.get('topic', '')}
- 타깃 사용자: {inputs.get('target', '')}
- 원하는 영상 길이: {inputs.get('length', '')}
- 촬영 방식: {inputs.get('shooting', '')}
- 콘텐츠 스타일: {inputs.get('style', '')}

작성 규칙:
- title: 화면 상단에 들어갈 짧은 영상 제목(15자 이내)
- hook: 첫 1~2초에 시청자를 붙잡는 후킹 문구
- badge: 화면에 고정 표시할 핵심 배지 문구(8자 이내, 예: "3초 꿀팁")
- script: 처음부터 끝까지 읽을 전체 나레이션 대본
- scenes: 장면별 구성. 각 장면에 나레이션(narration, TTS로 읽을 문장), 화면 자막(subtitle, 20자 이내),
  화면 구성(visual), 촬영 방법(method), 구도(composition), 각도(angle), 거리(distance),
  촬영 동작(action), 소품(props), 권장 촬영 길이(duration_sec, 초) 를 구체적으로 작성
- 첫 장면은 후킹, 마지막 장면은 엔딩 CTA를 포함
- 장면별 duration_sec 합계가 원하는 영상 길이와 비슷하도록 구성
- cta: 엔딩 CTA 문구(팔로우/저장 유도 등)
"""


def generate_plan_gemini(inputs, api_key, model="gemini-2.5-flash", timeout=180):
    """Gemini API를 1회 호출해 기획을 생성한다."""
    if not api_key:
        raise ValueError("Gemini API 키가 설정되지 않았습니다. [설정] 탭에서 입력하세요.")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    body = {
        "contents": [{"role": "user", "parts": [{"text": build_gemini_prompt(inputs)}]}],
        "generationConfig": {"responseMimeType": "application/json", "responseSchema": PLAN_SCHEMA,
                             "temperature": 0.8},
    }
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), method="POST",
                                 headers={"Content-Type": "application/json", "x-goog-api-key": api_key})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            result = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")
        try:
            detail = json.loads(detail)["error"]["message"]
        except (ValueError, KeyError, TypeError):
            pass
        raise RuntimeError(f"Gemini API 오류 (HTTP {e.code}): {detail}") from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"Gemini API 연결 실패: {e.reason}") from None
    try:
        parts = result["candidates"][0]["content"]["parts"]
        text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        plan = normalize_plan(json.loads(text))
    except (KeyError, IndexError, ValueError) as e:
        reason = result.get("promptFeedback") or result.get("candidates", [{}])[0].get("finishReason")
        raise RuntimeError(f"Gemini 응답을 해석하지 못했습니다: {reason or e}") from None
    if not plan["scenes"]:
        raise RuntimeError("Gemini 응답에 장면 정보가 없습니다.")
    return plan


# ---------------------------------------------------------------- 촬영 가이드

def build_shooting_guide(project):
    plan = project["plan"]
    lines = [f"# 촬영 가이드 - {plan['title'] or project['name']}", ""]
    for label, key in (("후킹", "hook"), ("핵심 배지", "badge"), ("엔딩 CTA", "cta")):
        if plan.get(key):
            lines.append(f"- {label}: {plan[key]}")
    if project.get("inputs", {}).get("shooting"):
        lines.append(f"- 촬영 방식: {project['inputs']['shooting']}")
    total = sum(s["duration_sec"] for s in plan["scenes"])
    lines += [f"- 장면 수: {len(plan['scenes'])} / 권장 총 길이: {total:g}초", ""]
    for s in plan["scenes"]:
        lines.append(f"## 장면 {s['no']} ({s['duration_sec']:g}초)")
        for key in SCENE_FIELDS[1:-1]:
            if s.get(key):
                lines.append(f"- {SCENE_LABELS[key]}: {s[key]}")
        lines.append("")
    return "\n".join(lines)


def save_shooting_guide(project):
    path = os.path.join(project_dir(project), "shooting_guide.md")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(build_shooting_guide(project))
    return path


# ---------------------------------------------------------------- FFmpeg / FFprobe

def _creationflags():
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


def run_cmd(args, timeout=3600):
    try:
        proc = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                              creationflags=_creationflags(), timeout=timeout)
    except FileNotFoundError:
        raise RuntimeError(f"실행 파일을 찾을 수 없습니다: {args[0]} (설정에서 경로를 확인하세요)") from None
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{os.path.basename(args[0])} 실행 시간 초과 ({timeout}초)") from None
    if proc.returncode != 0:
        tail = "\n".join(proc.stderr.strip().splitlines()[-8:])
        raise RuntimeError(f"{os.path.basename(args[0])} 실행 실패:\n{tail}")
    return proc


def probe_media(path, cfg):
    """{'duration', 'width', 'height', 'has_video', 'has_audio'} 반환."""
    if not os.path.exists(path):
        raise FileNotFoundError(f"파일이 없습니다: {path}")
    out = run_cmd([cfg.get("ffprobe_path") or "ffprobe", "-v", "error", "-print_format", "json",
                   "-show_format", "-show_streams", path]).stdout
    data = json.loads(out)
    info = {"duration": float(data.get("format", {}).get("duration") or 0), "width": 0, "height": 0,
            "has_video": False, "has_audio": False}
    for st in data.get("streams", []):
        if st.get("codec_type") == "video" and st.get("disposition", {}).get("attached_pic") != 1:
            info["has_video"] = True
            w, h = int(st.get("width") or 0), int(st.get("height") or 0)
            rotate = st.get("tags", {}).get("rotate") or next(
                (str(sd.get("rotation")) for sd in st.get("side_data_list", []) if "rotation" in sd), "0")
            if rotate.lstrip("-") in ("90", "270"):
                w, h = h, w
            info["width"], info["height"] = w, h
        elif st.get("codec_type") == "audio":
            info["has_audio"] = True
    return info


# ---------------------------------------------------------------- 촬영 영상

def add_videos(project, paths, video_type, cfg):
    """영상 경로를 프로젝트에 등록한다(파일은 복사/수정하지 않음). 추가된 개수 반환."""
    existing = {os.path.normcase(os.path.abspath(v["path"])) for v in project["videos"]}
    added = 0
    for p in paths:
        p = os.path.abspath(p)
        if os.path.normcase(p) in existing:
            continue
        info = probe_media(p, cfg)
        if not info["has_video"]:
            raise ValueError(f"영상 스트림이 없는 파일입니다: {p}")
        project["videos"].append({"path": p, "type": video_type, "duration": round(info["duration"], 2),
                                  "width": info["width"], "height": info["height"], "memo": ""})
        existing.add(os.path.normcase(p))
        added += 1
    update_videos_status(project)
    return added


def update_videos_status(project):
    if project["videos"]:
        set_status(project, "videos", "done", f"{len(project['videos'])}개 등록")
    else:
        set_status(project, "videos", "pending", "")


# ---------------------------------------------------------------- 자막(SRT)

def _srt_time(sec):
    ms = int(round(max(sec, 0) * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_srt(cues, path):
    """cues: [(start_sec, end_sec, text)]"""
    lines = []
    for i, (start, end, text) in enumerate(cues, 1):
        lines += [str(i), f"{_srt_time(start)} --> {_srt_time(end)}", text.strip(), ""]
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    os.replace(tmp, path)


def parse_srt_text(text):
    cues = []
    pattern = re.compile(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)")
    for block in re.split(r"\n\s*\n", text.replace("\r\n", "\n").strip()):
        lines = block.strip().splitlines()
        for i, line in enumerate(lines):
            m = pattern.search(line)
            if m:
                g = [int(x) for x in m.groups()]
                start = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000
                end = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000
                body = "\n".join(lines[i + 1:]).strip()
                if body:
                    cues.append((start, end, body))
                break
    return cues


def read_srt(path):
    with open(path, "r", encoding="utf-8-sig") as f:
        return parse_srt_text(f.read())


# ---------------------------------------------------------------- 나레이션: Edge-TTS

def _signed(value, unit):
    value = int(value)
    return f"{'+' if value >= 0 else ''}{value}{unit}"


async def _tts_save(text, voice, rate, pitch, path):
    import edge_tts
    await edge_tts.Communicate(text, voice, rate=_signed(rate, "%"), pitch=_signed(pitch, "Hz")).save(path)


def generate_tts(project, cfg, voice, rate, pitch, gap=0.3, log=print):
    """장면별 나레이션을 Edge-TTS로 생성 → 하나의 MP3로 합치고 장면 자막 SRT를 만든다."""
    scenes = [s for s in project["plan"]["scenes"] if s["narration"].strip()]
    if not scenes:
        # 장면 없이 전체 대본만 있는 기획: 대본 줄(문단)마다 하나의 나레이션/자막 구간
        lines = [ln.strip() for ln in project["plan"].get("script", "").splitlines() if ln.strip()]
        scenes = [{"narration": ln, "subtitle": ln} for ln in lines]
    if not scenes:
        raise ValueError("나레이션이 있는 장면이나 전체 대본이 없습니다. 기획을 먼저 작성하세요.")
    ndir = os.path.join(project_dir(project), "narration")
    parts_dir = os.path.join(ndir, "tts_parts")
    os.makedirs(parts_dir, exist_ok=True)
    parts, cues, cursor = [], [], 0.0
    for i, s in enumerate(scenes, 1):
        part = os.path.join(parts_dir, f"scene_{i:02d}.mp3")
        log(f"TTS 생성 중... 장면 {i}/{len(scenes)}")
        asyncio.run(_tts_save(s["narration"], voice, rate, pitch, part))
        dur = probe_media(part, cfg)["duration"]
        cues.append((cursor, cursor + dur, s["subtitle"] or s["narration"]))
        cursor += dur + gap
        parts.append(part)

    audio_path = os.path.join(ndir, "narration_tts.mp3")
    tmp = os.path.join(ndir, "narration_tts.tmp.mp3")
    args = [cfg.get("ffmpeg_path") or "ffmpeg", "-y", "-hide_banner"]
    for p in parts:
        args += ["-i", p]
    def chain(i):
        pad = f",apad=pad_dur={gap}" if gap > 0 and i < len(parts) - 1 else ""
        return f"[{i}:a]aresample=44100,aformat=channel_layouts=mono{pad}[a{i}];"
    chains = "".join(chain(i) for i in range(len(parts)))
    concat = "".join(f"[a{i}]" for i in range(len(parts))) + f"concat=n={len(parts)}:v=0:a=1[out]"
    args += ["-filter_complex", chains + concat, "-map", "[out]", "-c:a", "libmp3lame", "-b:a", "192k", tmp]
    run_cmd(args)
    os.replace(tmp, audio_path)
    srt_path = os.path.join(ndir, "subtitles.srt")
    write_srt(cues, srt_path)
    project["narration"].update({"method": "tts", "audio_path": audio_path, "srt_path": srt_path,
                                 "source_audio": "", "voice": voice, "rate": rate, "pitch": pitch,
                                 "duration": round(probe_media(audio_path, cfg)["duration"], 3)})
    set_status(project, "narration", "done", f"Edge-TTS ({voice})")
    return audio_path, srt_path


# ---------------------------------------------------------------- 나레이션: 직접 녹음 + Whisper

_whisper_cache = {}


def transcribe_recording(project, cfg, audio_path, model_name="small", log=print):
    """녹음 파일을 Whisper로 인식해 SRT를 만든다. 원본 녹음 파일은 수정하지 않는다."""
    audio_path = os.path.abspath(audio_path)
    info = probe_media(audio_path, cfg)
    if not info["has_audio"]:
        raise ValueError("오디오 스트림이 없는 파일입니다.")
    try:
        import whisper
    except ImportError:
        raise RuntimeError("openai-whisper가 설치되어 있지 않습니다: pip install openai-whisper") from None
    if model_name not in _whisper_cache:
        log(f"Whisper 모델 로드 중: {model_name} (최초 1회 다운로드)")
        _whisper_cache.clear()
        _whisper_cache[model_name] = whisper.load_model(model_name)
    log("음성 인식 중...")
    result = _whisper_cache[model_name].transcribe(audio_path, language="ko", fp16=False)
    cues = [(seg["start"], seg["end"], seg["text"].strip()) for seg in result.get("segments", [])
            if seg["text"].strip()]
    if not cues:
        raise RuntimeError("인식된 음성이 없습니다.")
    ndir = os.path.join(project_dir(project), "narration")
    os.makedirs(ndir, exist_ok=True)
    srt_path = os.path.join(ndir, "subtitles.srt")
    write_srt(cues, srt_path)
    project["narration"].update({"method": "record", "audio_path": audio_path, "source_audio": audio_path,
                                 "srt_path": srt_path, "voice": "", "duration": round(info["duration"], 3)})
    set_status(project, "narration", "done", f"직접 녹음 + Whisper({model_name})")
    return srt_path


# ---------------------------------------------------------------- CapCut (pyCapCut)

def list_templates():
    if not os.path.isdir(TEMPLATES_DIR):
        return []
    return sorted(d for d in os.listdir(TEMPLATES_DIR) if find_draft_json(os.path.join(TEMPLATES_DIR, d)))


def find_draft_json(folder):
    for name in ("draft_content.json", "draft_info.json"):
        path = os.path.join(folder, name)
        if os.path.isfile(path):
            return path
    return ""


def _load_script(json_path):
    import pycapcut as cc
    try:
        read_json(json_path)
    except ValueError:
        raise RuntimeError("CapCut 초안 JSON을 읽을 수 없습니다. 암호화된 초안(최신 CapCut)일 수 있습니다. "
                           "pyCapCut이 지원하는 버전의 CapCut으로 만든 템플릿을 사용하세요.") from None
    return cc.ScriptFile.load_template(json_path)


def _text_of(script, material_id):
    for mat in script.imported_materials.get("texts", []):
        if mat.get("id") == material_id:
            try:
                return json.loads(mat["content"]).get("text", "")
            except (ValueError, TypeError, KeyError):
                return str(mat.get("content", ""))
    for tpl in script.imported_materials.get("text_templates", []):
        if tpl.get("id") == material_id:
            ids = [r.get("text_material_id") for r in tpl.get("text_info_resources", [])]
            return " ".join(_text_of(script, i) for i in ids)
    return ""


def find_placeholders(script, cfg):
    """템플릿 텍스트 중 플레이스홀더를 찾는다. {'title': [(track, idx)], 'badge': [...], 'subtitle': [...]}"""
    import pycapcut as cc
    keys = {"title": cfg["placeholder_title"], "badge": cfg["placeholder_badge"],
            "subtitle": cfg["placeholder_subtitle"]}
    found = {k: [] for k in keys}
    for track in script.imported_tracks:
        if track.track_type != cc.TrackType.text:
            continue
        for idx, seg in enumerate(track.segments):
            text = _text_of(script, seg.material_id)
            for key, token in keys.items():
                if token and token in text:
                    found[key].append((track, idx))
    return found


def inspect_template(template_name, cfg):
    """템플릿 점검 결과를 문자열로 반환."""
    import pycapcut as cc
    path = find_draft_json(os.path.join(TEMPLATES_DIR, template_name))
    if not path:
        raise FileNotFoundError("템플릿 폴더에 draft_content.json 이 없습니다.")
    script = _load_script(path)
    found = find_placeholders(script, cfg)
    videos = [t for t in script.imported_tracks if t.track_type == cc.TrackType.video]
    lines = [f"해상도: {script.width}x{script.height}, 길이: {script.duration / 1e6:.1f}초",
             f"영상 트랙: {len(videos)}개 " + str([len(t.segments) for t in videos])]
    for key, label in (("title", "제목"), ("badge", "핵심 배지"), ("subtitle", "자막")):
        lines.append(f"{label} 플레이스홀더({cfg['placeholder_' + key]}): {len(found[key])}개")
    return "\n".join(lines)


def _new_id():
    return str(uuid.uuid4()).upper()


def _clone_segment(script, seg, clone_main_material):
    """세그먼트와 참조 머티리얼(애니메이션 등)을 새 ID로 복제해 디자인을 그대로 유지한다."""
    from pycapcut.template_mode import ImportedMediaSegment, ImportedSegment
    raw = copy.deepcopy(seg.export_json())
    raw["id"] = _new_id()
    id_map = {}
    targets = list(raw.get("extra_material_refs", []))
    if clone_main_material:
        targets.append(raw["material_id"])
    for mats in script.imported_materials.values():
        if not isinstance(mats, list):
            continue
        for mat in list(mats):
            if isinstance(mat, dict) and mat.get("id") in targets and mat["id"] not in id_map:
                new = copy.deepcopy(mat)
                new["id"] = _new_id()
                id_map[mat["id"]] = new["id"]
                mats.append(new)
                # 텍스트 템플릿은 하위 텍스트 머티리얼도 복제해야 장면별 자막이 서로 덮어쓰지 않는다
                for res in new.get("text_info_resources") or []:
                    texts = script.imported_materials.get("texts", [])
                    for sub in list(texts):
                        if sub.get("id") == res.get("text_material_id"):
                            sub_new = copy.deepcopy(sub)
                            sub_new["id"] = _new_id()
                            texts.append(sub_new)
                            res["text_material_id"] = sub_new["id"]
                            break
    raw["extra_material_refs"] = [id_map.get(i, i) for i in raw.get("extra_material_refs", [])]
    raw["material_id"] = id_map.get(raw["material_id"], raw["material_id"])
    cls = ImportedMediaSegment if "source_timerange" in raw and raw["source_timerange"] else ImportedSegment
    return cls(raw)


def _set_range(seg, start_us, dur_us):
    import pycapcut as cc
    seg.target_timerange = cc.Timerange(int(start_us), max(int(dur_us), 1))


def _place_videos(script, cfg, videos, total_us):
    import pycapcut as cc
    tracks = [t for t in script.imported_tracks if t.track_type == cc.TrackType.video]
    if not tracks:
        raise RuntimeError("템플릿에 영상 트랙이 없습니다.")
    idx = min(int(cfg.get("video_track_index", 0)), len(tracks) - 1)
    track = tracks[idx]
    if not track.segments:
        raise RuntimeError("템플릿 영상 트랙에 교체할 영상 클립이 없습니다.")
    base = track.segments[-1]
    cursor = track.segments[0].start
    new_segments = []
    for i, video in enumerate(videos):
        if total_us and cursor >= total_us:
            break
        seg = track.segments[i] if i < len(track.segments) else _clone_segment(script, base, False)
        material = cc.VideoMaterial(video["path"])
        speed = float(seg.raw_data.get("speed") or 1.0) or 1.0
        src_dur = material.duration
        tgt_dur = int(src_dur / speed)
        if total_us and cursor + tgt_dur > total_us:
            tgt_dur = int(total_us - cursor)
            src_dur = int(tgt_dur * speed)
        seg.material_id = material.material_id
        seg.source_timerange = cc.Timerange(0, src_dur)
        _set_range(seg, cursor, tgt_dur)
        script.add_material(material)
        new_segments.append(seg)
        cursor += tgt_dur
    track.segments = new_segments
    return cursor


def create_capcut_draft(project, cfg, template_name, overwrite=False, log=print):
    """templates/의 CapCut 템플릿을 CapCut 초안 폴더에 복제하고 영상/제목/배지/자막을 교체한다.

    원본 템플릿은 수정하지 않는다. 반환: (생성된 초안 폴더 경로, 교체하지 못한 항목 목록).
    """
    drafts_dir = cfg.get("capcut_drafts_dir", "")
    if not drafts_dir or not os.path.isdir(drafts_dir):
        raise FileNotFoundError("CapCut 초안 폴더가 없습니다. [설정]에서 경로를 지정하세요.")
    src = os.path.join(TEMPLATES_DIR, template_name)
    if not find_draft_json(src):
        raise FileNotFoundError(f"템플릿을 찾을 수 없습니다: {src}")
    videos = [v for v in project["videos"] if os.path.exists(v["path"])]
    if not videos:
        raise ValueError("등록된(존재하는) 촬영 영상이 없습니다.")

    # 템플릿을 먼저 메모리에서 검증 (실패 시 아무 파일도 만들지 않음)
    _load_script(find_draft_json(src))

    prev = project["capcut"]
    prev_path = prev.get("draft_path", "")
    if overwrite and prev.get("created_by_app") and prev_path and os.path.isdir(prev_path):
        dst = prev_path
        draft_name = os.path.basename(os.path.normpath(dst))
    else:
        draft_name = f"reels_{project['id']}"
        dst = os.path.join(drafts_dir, draft_name)
        while os.path.exists(dst) or os.path.exists(dst + ".creating"):
            draft_name = f"reels_{project['id']}_{uuid.uuid4().hex[:4]}"
            dst = os.path.join(drafts_dir, draft_name)
    staging = dst + ".creating"
    if os.path.exists(staging):
        shutil.rmtree(staging)
    shutil.copytree(src, staging)
    try:
        json_path = find_draft_json(staging)
        script = _load_script(json_path)
        template_duration = script.duration
        found = find_placeholders(script, cfg)

        narration_us = int(float(project["narration"].get("duration") or 0) * 1e6)
        cues = []
        srt = project["narration"].get("srt_path")
        if srt and os.path.exists(srt):
            cues = read_srt(srt)
        fit_us = narration_us if cfg.get("fit_video_to_narration", True) else 0
        log("영상 교체 중...")
        video_end = _place_videos(script, cfg, videos, fit_us)
        total_us = max(video_end, narration_us)

        plan = project["plan"]
        for key, text in (("title", plan["title"]), ("badge", plan["badge"])):
            for track, idx in found[key]:
                script.replace_text(track, idx, text or " ")
                seg = track.segments[idx]
                if seg.start <= 100000 and seg.end >= template_duration - 100000:
                    _set_range(seg, seg.start, total_us - seg.start)

        if found["subtitle"]:
            log("자막 교체 중...")
            if not cues:
                cues = [(0, total_us / 1e6, s["subtitle"]) for s in plan["scenes"][:1]] if plan["scenes"] else []
            by_track = {}
            for track, idx in found["subtitle"]:
                by_track.setdefault(id(track), (track, []))[1].append(idx)
            track, idxs = next(iter(by_track.values()))
            placeholder_segs = [track.segments[i] for i in idxs]
            others = [s for i, s in enumerate(track.segments) if i not in idxs]
            new_segs = []
            for i, (start, end, text) in enumerate(cues):
                seg = placeholder_segs[i] if i < len(placeholder_segs) else _clone_segment(script, placeholder_segs[-1], True)
                _set_range(seg, start * 1e6, (end - start) * 1e6)
                new_segs.append((seg, text))
            track.segments = sorted(others + [s for s, _ in new_segs], key=lambda s: s.start)
            for seg, text in new_segs:
                script.replace_text(track, track.segments.index(seg), text)
            for other_track, other_idxs in list(by_track.values())[1:]:
                other_track.segments = [s for i, s in enumerate(other_track.segments) if i not in other_idxs]
            if cues:
                total_us = max(total_us, int(cues[-1][1] * 1e6))

        script.duration = total_us
        script.save()
        other = os.path.join(staging, "draft_info.json" if json_path.endswith("draft_content.json") else "draft_content.json")
        if os.path.exists(other):
            shutil.copy2(json_path, other)
        _update_draft_meta(staging, dst, draft_name, total_us)
        old = None
        if os.path.exists(dst):
            old = f"{dst}.old_{uuid.uuid4().hex[:6]}"
            os.replace(dst, old)
        try:
            os.replace(staging, dst)
        except Exception:
            if old:
                os.replace(old, dst)
            raise
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    if old:
        shutil.rmtree(old, ignore_errors=True)

    project["capcut"] = {"template": template_name, "draft_name": draft_name, "draft_path": dst,
                         "created_by_app": True}
    missing = [label for key, label in (("title", "제목"), ("badge", "배지"), ("subtitle", "자막")) if not found[key]]
    msg = draft_name + (f" (템플릿에 {', '.join(missing)} 플레이스홀더 없음)" if missing else "")
    set_status(project, "capcut", "done", msg)
    return dst, missing


def _update_draft_meta(folder, final_path, draft_name, duration_us):
    meta_path = os.path.join(folder, "draft_meta_info.json")
    if not os.path.exists(meta_path):
        return
    try:
        meta = read_json(meta_path)
    except ValueError:
        return
    now_us = int(time.time() * 1e6)
    meta.update({"draft_name": draft_name, "draft_fold_path": final_path.replace("\\", "/"),
                 "draft_id": _new_id(), "tm_draft_create": now_us, "tm_draft_modified": now_us,
                 "tm_duration": duration_us})
    if "draft_root_path" in meta:
        meta["draft_root_path"] = os.path.dirname(final_path).replace("\\", "/")
    write_json_atomic(meta_path, meta)
    if os.path.exists(meta_path + ".bak"):
        os.remove(meta_path + ".bak")


# ---------------------------------------------------------------- 최종 합성

def compose_final(project, cfg, silent_video, log=print):
    """CapCut에서 출력한 무음 영상 + 나레이션 → output/<id>/final_reel.mp4 (1080x1920, 배경음악 없음)."""
    audio = project["narration"].get("audio_path")
    if not audio or not os.path.exists(audio):
        raise FileNotFoundError("나레이션 파일이 없습니다. 나레이션 단계를 먼저 진행하세요.")
    silent_video = os.path.abspath(silent_video)
    v = probe_media(silent_video, cfg)
    if not v["has_video"]:
        raise ValueError("선택한 파일에 영상 스트림이 없습니다.")
    a = probe_media(audio, cfg)
    total = max(v["duration"], a["duration"])
    vf = ("scale=1080:1920:force_original_aspect_ratio=decrease,"
          "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:color=black,setsar=1")
    if a["duration"] > v["duration"] + 0.05:
        vf += f",tpad=stop_mode=clone:stop_duration={a['duration'] - v['duration']:.3f}"
        log(f"나레이션이 영상보다 {a['duration'] - v['duration']:.1f}초 길어 마지막 프레임을 연장합니다.")
    out_dir = output_dir(project)
    out = os.path.join(out_dir, "final_reel.mp4")
    tmp = os.path.join(out_dir, "final_reel.tmp.mp4")
    if os.path.normcase(silent_video) in (os.path.normcase(os.path.abspath(out)), os.path.normcase(os.path.abspath(tmp))):
        raise ValueError(f"선택한 영상이 최종 출력 경로와 같습니다. 다른 이름으로 저장한 무음 영상을 선택하세요.\n{out}")
    os.makedirs(out_dir, exist_ok=True)
    log("FFmpeg 합성 중...")
    run_cmd([cfg.get("ffmpeg_path") or "ffmpeg", "-y", "-hide_banner", "-i", silent_video, "-i", audio,
             "-filter_complex", f"[0:v]{vf}[v];[1:a]aresample=48000,apad[a]",
             "-map", "[v]", "-map", "[a]", "-t", f"{total:.3f}",
             "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p", "-r", "30",
             "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", tmp])
    check = probe_media(tmp, cfg)
    if (check["width"], check["height"]) != (1080, 1920) or not check["has_audio"]:
        os.remove(tmp)
        raise RuntimeError("출력 영상 검증 실패 (해상도 또는 오디오)")
    os.replace(tmp, out)
    project["final"] = {"silent_video": silent_video, "output_path": out}
    set_status(project, "final", "done", f"{check['duration']:.1f}초")
    return out


# ---------------------------------------------------------------- 기타

def open_path(path):
    """파일/폴더를 OS 기본 프로그램으로 연다."""
    if not path or not os.path.exists(path):
        raise FileNotFoundError(f"경로가 없습니다: {path}")
    if sys.platform == "win32":
        os.startfile(path)
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])
