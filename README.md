# auto-reels

개인용 인스타그램 릴스 제작 자동화 프로그램 (Windows · Python · Tkinter).

기획 → 촬영 가이드 → 촬영 영상 등록 → 나레이션 → CapCut 초안 → 최종 합성(`final_reel.mp4`)을 단계별로 실행하고,
언제든 종료 후 이어서 작업할 수 있습니다. 모든 단계는 독립 실행/재실행할 수 있으며 진행 상태는 자동 저장됩니다.

## 설치 (Windows)

1. Python 3.10 이상 설치 (설치 시 *Add python.exe to PATH* 체크, Tkinter 포함).
2. FFmpeg 설치 후 `ffmpeg`/`ffprobe`를 PATH에 추가하거나 [설정] 탭에서 경로 지정.
   예: `winget install Gyan.FFmpeg`
3. 의존성 설치

   ```bat
   pip install -r requirements.txt
   ```

   Whisper(직접 녹음 자막)를 쓰지 않는다면 `openai-whisper`는 생략해도 됩니다.
   Whisper는 첫 실행 시 모델을 내려받습니다(small ≈ 460MB).
4. 실행

   ```bat
   python main.py
   ```

## 폴더 구조

| 경로 | 내용 |
| --- | --- |
| `main.py` | UI 및 전체 작업 흐름 |
| `utils.py` | Gemini · 프로젝트 · TTS · Whisper · FFmpeg · CapCut 처리 함수 |
| `config.json` | API 키와 사용자 설정 (첫 실행 시 자동 생성, git 제외) |
| `projects/<id>/project.json` | 프로젝트 데이터(기획, 상태, 파일 경로) |
| `projects/<id>/` | 촬영 가이드, 나레이션 MP3, SRT 등 생성 파일 |
| `templates/` | 사용자가 준비한 CapCut 템플릿 폴더 |
| `output/<프로젝트>/final_reel.mp4` | 최종 영상 |

## 사용 방법

1. **설정** 탭: Gemini API 키(Google AI Studio), 모델(기본 `gemini-2.5-flash`), CapCut 초안 폴더 지정.
   - CapCut 초안 폴더 예: `C:\Users\<사용자>\AppData\Local\CapCut\User Data\Projects\com.lveditor.draft`
2. **새 프로젝트**
   - A. AI 기획 생성: 주제/타깃/길이/촬영 방식/스타일 입력 → Gemini 1회 호출.
   - B. 기존 기획 가져오기: 텍스트 붙여넣기 또는 JSON 파일 → 변환 미리보기에서 확인·수정 → 저장 (Gemini 호출 없음).
3. **① 기획**: 제목·후킹·배지·CTA·대본·장면 편집. [AI로 재생성]을 누를 때만 Gemini를 다시 호출합니다.
4. **② 촬영 가이드**: 장면별 촬영 방법/구도/각도/거리/동작/소품/권장 길이. 기획 수정 시 자동 갱신.
5. **③ 촬영 영상**: 촬영한 영상 파일 등록(손 촬영 / PC·스마트폰 화면 녹화 / 자료 화면 / 혼합). 원본은 복사·수정하지 않고 경로만 저장.
6. **④ 나레이션**: Edge-TTS(목소리·속도·높낮이) 또는 직접 녹음 MP3/WAV + Whisper → SRT. 자막은 직접 수정 가능.
7. **⑤ CapCut**: 템플릿 선택 → [CapCut 초안 생성] → CapCut에서 초안을 열어 확인·수정 → **오디오 없이** MP4(1080×1920)로 내보내기.
8. **⑥ 최종 합성**: 내보낸 무음 MP4 선택 → FFmpeg로 나레이션 합성 → `final_reel.mp4` (1080×1920, 9:16, 배경음악 없음).

## CapCut 템플릿 준비

1. CapCut에서 원하는 디자인으로 프로젝트를 만듭니다(9:16).
2. 텍스트 레이어 내용을 플레이스홀더로 입력합니다. 폰트·색상·위치·애니메이션은 그대로 유지됩니다.
   - 제목: `{{TITLE}}` / 핵심 배지: `{{BADGE}}` / 장면 자막: `{{SUBTITLE}}` (자막은 1개만 있어도 장면 수만큼 복제)
3. 영상 트랙에 임시 영상을 1개 이상 배치합니다. 등록한 촬영 영상이 이 트랙에 순서대로 배치됩니다.
4. CapCut 초안 폴더에서 해당 프로젝트 폴더를 `templates/` 아래로 **복사**합니다.
5. ⑤ CapCut 탭에서 [템플릿 점검]으로 플레이스홀더 인식 여부를 확인합니다.

> pyCapCut은 CapCut 데스크톱 5.x 이하의 암호화되지 않은 초안(`draft_content.json`)을 지원합니다.
> 템플릿 원본과 기존 CapCut 프로젝트는 수정하지 않고, 항상 새 초안 폴더를 만듭니다.

## 데이터 안전

- 프로젝트 JSON은 임시 파일에 쓴 뒤 교체하며 직전 버전을 `.bak`로 보관합니다(손상 시 자동 복구).
- 단계 실행이 실패해도 기존 프로젝트 데이터와 결과물은 유지됩니다.
- 프로젝트 삭제 시 원본 영상/녹음 파일은 삭제하지 않으며, 프로그램이 만든 파일·CapCut 초안 삭제 여부를 확인합니다.
- API 키는 로컬 `config.json`에만 저장됩니다(환경 변수 `GEMINI_API_KEY`도 사용 가능).

## 테스트

```bash
python -m unittest test_utils -v            # 기본 테스트 (FFmpeg 필요)
RUN_SLOW=1 python -m unittest test_utils    # Edge-TTS/Whisper 포함 (네트워크·모델 다운로드)
```
