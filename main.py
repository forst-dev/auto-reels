"""릴스 자동 제작기 - Tkinter UI 및 전체 작업 흐름 제어."""

import copy
import json
import os
import re
import queue
import threading
import tkinter as tk
import traceback
from tkinter import filedialog, messagebox, simpledialog, ttk

import utils

PAD = {"padx": 6, "pady": 4}


class App:
    def __init__(self, root):
        self.root = root
        self.cfg = utils.load_config()
        utils.ensure_dirs()
        utils.apply_tool_paths(self.cfg)
        self.project = None
        self.plan_dirty = False
        self.busy = False
        self.events = queue.Queue()

        root.title("릴스 자동 제작기")
        scale = max(1.0, float(root.tk.call("tk", "scaling")) / (96 / 72))
        width = min(int(1320 * scale), root.winfo_screenwidth() - 40)
        height = min(int(880 * scale), root.winfo_screenheight() - 80)
        root.geometry(f"{width}x{height}")
        root.minsize(min(int(1000 * scale), width), min(int(680 * scale), height))
        root.protocol("WM_DELETE_WINDOW", self.on_close)

        paned = ttk.PanedWindow(root, orient="horizontal")
        paned.pack(fill="both", expand=True)
        left = ttk.Frame(paned, width=300)
        right = ttk.Frame(paned)
        paned.add(left, weight=0)
        paned.add(right, weight=1)
        self.build_project_list(left)
        self.build_main(right)

        self.root.after(100, self.poll_events)
        self.refresh_list()
        last = self.cfg.get("last_project")
        if last and os.path.exists(utils.project_json_path(last)):
            self.open_project(last)
        else:
            self.show_project()

    # ------------------------------------------------------------ 공통
    def log(self, msg):
        self.events.put(("log", msg))

    def poll_events(self):
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "log":
                    self.log_text.configure(state="normal")
                    self.log_text.insert("end", payload + "\n")
                    self.log_text.see("end")
                    self.log_text.configure(state="disabled")
                elif kind == "call":
                    try:
                        payload()
                    except Exception as e:
                        traceback.print_exc()
                        messagebox.showerror("오류", str(e))
        except queue.Empty:
            pass
        self.root.after(100, self.poll_events)

    def run_task(self, title, work, on_success=None):
        """work()를 백그라운드에서 실행. 성공 시 on_success(result)를 UI 스레드에서 호출."""
        if self.busy:
            messagebox.showinfo("작업 중", "다른 작업이 진행 중입니다.")
            return
        self.busy = True
        self.progress.start(12)
        self.log(f"▶ {title} 시작")

        def runner():
            try:
                result = work()
            except Exception as e:  # noqa: BLE001 - 모든 오류를 사용자에게 보고
                err = str(e) or e.__class__.__name__
                self.log(traceback.format_exc().strip().splitlines()[-1])
                self.events.put(("call", lambda: self.finish_task(title, None, err, on_success)))
            else:
                self.events.put(("call", lambda: self.finish_task(title, result, None, on_success)))

        threading.Thread(target=runner, daemon=True).start()

    def finish_task(self, title, result, error, on_success):
        self.busy = False
        self.progress.stop()
        if error:
            self.log(f"✖ {title} 실패: {error}")
            messagebox.showerror(f"{title} 실패", error)
        else:
            self.log(f"✔ {title} 완료")
            if on_success:
                on_success(result)

    def run_step(self, step, title, work, on_success=None):
        """프로젝트 사본에서 작업 → 성공 시에만 저장. 실패 시 기존 데이터 유지 + 상태만 '실패' 기록."""
        if not self.require_project():
            return
        self.flush_plan()
        pid = self.project["id"]
        before = copy.deepcopy(self.project)
        draft = copy.deepcopy(self.project)

        def done(result):
            # 작업 중 저장된 다른 변경(이름, 영상 목록, 기획 등)은 유지하고 이 단계가 바꾼 항목만 반영
            current = self.project and self.project["id"] == pid
            if current:
                self.flush_plan()
            latest = self.project if current else utils.load_project(pid)
            merged = copy.deepcopy(latest)
            for key, value in draft.items():
                if key == "status":
                    for step_key, st in value.items():
                        if st != before["status"].get(step_key):
                            merged["status"][step_key] = st
                elif value != before.get(key):
                    merged[key] = value
            utils.save_project(merged)
            try:
                utils.save_shooting_guide(merged)
            except OSError as e:
                self.log(f"촬영 가이드 저장 실패: {e}")
            if current:
                self.project = merged
                self.show_project()
            self.refresh_list()
            if on_success:
                on_success(result)

        def work_wrapper():
            try:
                return work(draft)
            except Exception as e:
                msg = str(e)[:200]

                def mark_error():
                    if self.project and self.project["id"] == pid:
                        utils.set_status(self.project, step, "error", msg)
                        utils.save_project(self.project)
                        self.show_status()
                self.events.put(("call", mark_error))
                raise

        self.run_task(title, work_wrapper, done)

    def require_project(self):
        if not self.project:
            messagebox.showinfo("프로젝트 없음", "프로젝트를 먼저 선택하거나 생성하세요.")
            return False
        return True

    def guarded(self, fn, *args):
        try:
            return fn(*args)
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("오류", str(e))
            return None

    # ------------------------------------------------------------ 프로젝트 목록
    def build_project_list(self, parent):
        ttk.Label(parent, text="프로젝트", font=("", 12, "bold")).pack(anchor="w", **PAD)
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *_: self.refresh_list())
        ttk.Entry(parent, textvariable=self.search_var).pack(fill="x", **PAD)
        cols = ("name", "source", "progress")
        self.tree = ttk.Treeview(parent, columns=cols, show="headings", selectmode="browse")
        for col, text, width in (("name", "이름", 150), ("source", "출처", 60), ("progress", "진행", 50)):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=width, stretch=(col == "name"))
        self.tree.pack(fill="both", expand=True, **PAD)
        self.tree.bind("<<TreeviewSelect>>", self.on_select_project)
        btns = ttk.Frame(parent)
        btns.pack(fill="x", **PAD)
        ttk.Button(btns, text="새 프로젝트", command=self.new_project_dialog).pack(fill="x", pady=2)
        ttk.Button(btns, text="이름 변경", command=self.rename_project).pack(fill="x", pady=2)
        ttk.Button(btns, text="삭제", command=self.delete_project).pack(fill="x", pady=2)
        ttk.Button(btns, text="프로젝트 폴더 열기",
                   command=lambda: self.project and self.guarded(utils.open_path, utils.project_dir(self.project))
                   ).pack(fill="x", pady=2)

    def refresh_list(self):
        self.tree.delete(*self.tree.get_children())
        for p in utils.list_projects(self.search_var.get()):
            source = "AI" if p["source"] == "ai" else "가져오기"
            self.tree.insert("", "end", iid=p["id"], values=(p["name"], source, p["progress"]))
        if self.project and self.tree.exists(self.project["id"]):
            self.tree.selection_set(self.project["id"])

    def on_select_project(self, _event=None):
        sel = self.tree.selection()
        if sel and (not self.project or sel[0] != self.project["id"]):
            self.open_project(sel[0])

    def open_project(self, pid):
        if self.busy:
            messagebox.showinfo("작업 중", "작업이 끝난 뒤 프로젝트를 전환하세요.")
            if self.project:
                self.tree.selection_set(self.project["id"])
            return
        self.flush_plan()
        try:
            self.project = utils.load_project(pid)
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("열기 실패", f"프로젝트를 열 수 없습니다: {e}")
            return
        self.cfg["last_project"] = pid
        self.guarded(utils.save_config, self.cfg)
        self.show_project()
        if self.tree.exists(pid):
            self.tree.selection_set(pid)
        self.log(f"프로젝트 열기: {self.project['name']}  (다음 단계: {utils.next_step(self.project) or '모두 완료'})")

    def rename_project(self):
        if not self.require_project():
            return
        name = simpledialog.askstring("이름 변경", "새 프로젝트 이름:", initialvalue=self.project["name"], parent=self.root)
        if name:
            self.flush_plan()
            if self.guarded(utils.rename_project, self.project, name) is None and self.project["name"] == name.strip():
                self.show_status()
                self.refresh_list()

    def delete_project(self):
        if not self.require_project() or self.busy:
            return
        p = self.project
        if not messagebox.askyesno("프로젝트 삭제", f"'{p['name']}' 프로젝트를 목록에서 삭제할까요?\n"
                                   "(촬영 원본 영상/녹음 파일은 삭제하지 않습니다)"):
            return
        gen = [g for g in utils.generated_files(p) if g != p["capcut"].get("draft_path")]
        delete_generated = messagebox.askyesno(
            "생성 파일 삭제", "프로그램이 생성한 파일(기획 JSON, 촬영 가이드, TTS 음성, 자막, 최종 영상)도 삭제할까요?\n\n"
            + "\n".join(gen) + "\n\n[아니요]를 누르면 파일은 그대로 두고 목록에서만 제거합니다.")
        delete_draft = False
        draft = p["capcut"].get("draft_path")
        if draft and p["capcut"].get("created_by_app") and os.path.isdir(draft):
            delete_draft = messagebox.askyesno("CapCut 초안 삭제",
                                               f"이 프로그램이 만든 CapCut 초안도 삭제할까요?\n{draft}")
        try:
            utils.delete_project(p, delete_generated, delete_draft)
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("삭제 실패", str(e))
            return
        self.log(f"프로젝트 삭제: {p['name']}")
        self.project = None
        self.plan_dirty = False
        self.cfg["last_project"] = ""
        self.guarded(utils.save_config, self.cfg)
        self.refresh_list()
        self.show_project()

    # ------------------------------------------------------------ 메인 영역
    def build_main(self, parent):
        header = ttk.Frame(parent)
        header.pack(fill="x", **PAD)
        self.title_label = ttk.Label(header, text="", font=("", 13, "bold"))
        self.title_label.pack(anchor="w")
        self.status_label = ttk.Label(header, text="", justify="left")
        self.status_label.pack(anchor="w", fill="x")
        header.bind("<Configure>", lambda e: self.status_label.configure(wraplength=max(200, e.width - 10)))

        bottom = ttk.Frame(parent)
        bottom.pack(side="bottom", fill="x", **PAD)
        self.progress = ttk.Progressbar(bottom, mode="indeterminate")
        self.progress.pack(fill="x")
        self.log_text = tk.Text(bottom, height=5, state="disabled", wrap="word")
        self.log_text.pack(fill="x")
        self.nb = ttk.Notebook(parent)
        self.nb.pack(fill="both", expand=True, **PAD)
        for title, builder in (("① 기획", self.build_plan_tab), ("② 촬영 가이드", self.build_guide_tab),
                               ("③ 촬영 영상", self.build_videos_tab), ("④ 나레이션", self.build_narration_tab),
                               ("⑤ CapCut", self.build_capcut_tab), ("⑥ 최종 합성", self.build_final_tab),
                               ("설정", self.build_settings_tab)):
            frame = ttk.Frame(self.nb)
            self.nb.add(frame, text=title)
            builder(frame)


    def show_project(self):
        self.show_status()
        self.load_plan_form()
        self.show_guide()
        self.show_videos()
        self.show_narration()
        self.show_capcut()
        self.show_final()

    def show_status(self):
        p = self.project
        if not p:
            self.title_label.configure(text="프로젝트를 선택하거나 [새 프로젝트]를 만드세요.")
            self.status_label.configure(text="")
            return
        source = "AI 생성" if p["source"] == "ai" else "외부 가져오기"
        self.title_label.configure(text=f"{p['name']}   ·   기획 출처: {source}")
        parts = [f"{label}: {utils.STATUS_LABELS[p['status'][key]['state']]}" for key, label in utils.STEPS]
        nxt = utils.next_step(p)
        self.status_label.configure(text="   |   ".join(parts) + (f"      → 다음 단계: {nxt}" if nxt else "      → 모두 완료"))

    # ------------------------------------------------------------ ① 기획
    def build_plan_tab(self, f):
        top = ttk.Frame(f)
        top.pack(fill="x", **PAD)
        self.plan_vars = {}
        for i, key in enumerate(("title", "hook", "badge", "cta")):
            ttk.Label(top, text=utils.PLAN_LABELS[key]).grid(row=i, column=0, sticky="w", **PAD)
            var = tk.StringVar()
            var.trace_add("write", lambda *_: self.mark_plan_dirty())
            ttk.Entry(top, textvariable=var).grid(row=i, column=1, sticky="ew", **PAD)
            self.plan_vars[key] = var
        top.columnconfigure(1, weight=1)
        ttk.Label(top, text="전체 대본").grid(row=4, column=0, sticky="nw", **PAD)
        self.script_text = tk.Text(top, height=5, wrap="word")
        self.script_text.grid(row=4, column=1, sticky="ew", **PAD)
        self.script_text.bind("<<Modified>>", self.on_script_modified)

        mid = ttk.Frame(f)
        mid.pack(fill="both", expand=True, **PAD)
        cols = ("no", "duration_sec", "narration", "subtitle", "visual")
        self.scene_tree = ttk.Treeview(mid, columns=cols, show="headings", height=8)
        for col, width in (("no", 40), ("duration_sec", 60), ("narration", 380), ("subtitle", 200), ("visual", 260)):
            self.scene_tree.heading(col, text=utils.SCENE_LABELS[col])
            self.scene_tree.column(col, width=width, stretch=col not in ("no", "duration_sec"))
        self.scene_tree.pack(side="left", fill="both", expand=True)
        self.scene_tree.bind("<Double-1>", lambda _e: self.edit_scene())
        sb = ttk.Scrollbar(mid, orient="vertical", command=self.scene_tree.yview)
        sb.pack(side="left", fill="y")
        self.scene_tree.configure(yscrollcommand=sb.set)

        btns = ttk.Frame(f)
        btns.pack(fill="x", padx=6)
        for text, cmd in (("장면 추가", self.add_scene), ("장면 편집", self.edit_scene), ("장면 삭제", self.delete_scene),
                          ("▲", lambda: self.move_scene(-1)), ("▼", lambda: self.move_scene(1))):
            ttk.Button(btns, text=text, command=cmd).pack(side="left", padx=2)
        acts = ttk.Frame(f)
        acts.pack(fill="x", **PAD)
        ttk.Button(acts, text="기획 저장", command=self.save_plan).pack(side="right", padx=2)
        ttk.Button(acts, text="AI로 재생성", command=self.regenerate_plan).pack(side="right", padx=2)
        ttk.Button(acts, text="JSON 내보내기", command=self.export_plan).pack(side="right", padx=2)
        self.scenes = []

    def on_script_modified(self, _e=None):
        if self.script_text.edit_modified():
            self.mark_plan_dirty()
            self.script_text.edit_modified(False)

    def mark_plan_dirty(self):
        if not getattr(self, "_loading_plan", False) and self.project:
            self.plan_dirty = True

    def load_plan_form(self):
        self._loading_plan = True
        plan = self.project["plan"] if self.project else utils.normalize_plan({})
        for key, var in self.plan_vars.items():
            var.set(plan.get(key, ""))
        self.script_text.delete("1.0", "end")
        self.script_text.insert("1.0", plan.get("script", ""))
        self.script_text.edit_modified(False)
        self.scenes = copy.deepcopy(plan["scenes"])
        self.refresh_scenes()
        self._loading_plan = False
        self.plan_dirty = False

    def refresh_scenes(self, select=None):
        self.scene_tree.delete(*self.scene_tree.get_children())
        for i, s in enumerate(self.scenes):
            s["no"] = i + 1
            self.scene_tree.insert("", "end", iid=str(i), values=(
                s["no"], f"{s['duration_sec']:g}", s["narration"].replace("\n", " "), s["subtitle"], s["visual"]))
        if select is not None and 0 <= select < len(self.scenes):
            self.scene_tree.selection_set(str(select))

    def collect_plan(self):
        plan = {key: var.get().strip() for key, var in self.plan_vars.items()}
        plan["script"] = self.script_text.get("1.0", "end").strip()
        plan["scenes"] = self.scenes
        return utils.normalize_plan(plan)

    def flush_plan(self):
        """편집 중인 기획을 자동 저장."""
        if self.project and self.plan_dirty:
            self.project["plan"] = self.collect_plan()
            try:
                utils.save_project(self.project)
                utils.save_shooting_guide(self.project)
                self.plan_dirty = False
                self.show_guide()
            except OSError as e:
                messagebox.showerror("저장 실패", str(e))

    def save_plan(self):
        if not self.require_project():
            return
        self.plan_dirty = True
        self.flush_plan()
        if not self.plan_dirty:
            utils.set_status(self.project, "plan", "done", self.project["status"]["plan"]["message"] or "수정됨")
            utils.save_project(self.project)
            self.show_status()
            self.log("기획 저장 완료")

    def selected_scene(self):
        sel = self.scene_tree.selection()
        return int(sel[0]) if sel else None

    def add_scene(self):
        if not self.require_project():
            return
        scene = {k: "" for k in utils.SCENE_FIELDS}
        scene["duration_sec"] = 3.0
        if self.scene_dialog(scene):
            idx = self.selected_scene()
            pos = len(self.scenes) if idx is None else idx + 1
            self.scenes.insert(pos, scene)
            self.mark_plan_dirty()
            self.refresh_scenes(pos)

    def edit_scene(self):
        idx = self.selected_scene()
        if idx is None:
            return
        scene = copy.deepcopy(self.scenes[idx])
        if self.scene_dialog(scene):
            self.scenes[idx] = scene
            self.mark_plan_dirty()
            self.refresh_scenes(idx)

    def delete_scene(self):
        idx = self.selected_scene()
        if idx is not None and messagebox.askyesno("장면 삭제", f"장면 {idx + 1}을 삭제할까요?"):
            del self.scenes[idx]
            self.mark_plan_dirty()
            self.refresh_scenes(min(idx, len(self.scenes) - 1))

    def move_scene(self, delta):
        idx = self.selected_scene()
        if idx is None or not 0 <= idx + delta < len(self.scenes):
            return
        self.scenes[idx], self.scenes[idx + delta] = self.scenes[idx + delta], self.scenes[idx]
        self.mark_plan_dirty()
        self.refresh_scenes(idx + delta)

    def scene_dialog(self, scene):
        win = tk.Toplevel(self.root)
        win.title("장면 편집")
        win.transient(self.root)
        widgets = {}
        for i, key in enumerate(utils.SCENE_FIELDS[1:]):
            ttk.Label(win, text=utils.SCENE_LABELS[key]).grid(row=i, column=0, sticky="nw", **PAD)
            if key in ("narration", "visual"):
                w = tk.Text(win, height=3, width=60, wrap="word")
                w.insert("1.0", scene[key])
            else:
                w = ttk.Entry(win, width=60)
                w.insert(0, f"{scene[key]:g}" if key == "duration_sec" else scene[key])
            w.grid(row=i, column=1, sticky="ew", **PAD)
            widgets[key] = w
        result = {"ok": False}

        def ok():
            for key, w in widgets.items():
                value = w.get("1.0", "end").strip() if isinstance(w, tk.Text) else w.get().strip()
                if key == "duration_sec":
                    try:
                        value = float(value or 0)
                    except ValueError:
                        messagebox.showerror("입력 오류", "권장 길이는 숫자로 입력하세요.", parent=win)
                        return
                scene[key] = value
            result["ok"] = True
            win.destroy()

        bar = ttk.Frame(win)
        bar.grid(row=len(widgets), column=0, columnspan=2, sticky="e", **PAD)
        ttk.Button(bar, text="확인", command=ok).pack(side="left", padx=2)
        ttk.Button(bar, text="취소", command=win.destroy).pack(side="left", padx=2)
        win.wait_visibility()
        win.grab_set()
        win.wait_window()
        return result["ok"]

    def regenerate_plan(self):
        if not self.require_project():
            return
        inputs = self.project.get("inputs") or {}
        if not inputs.get("topic"):
            messagebox.showinfo("재생성 불가", "이 프로젝트에는 AI 기획 입력값(주제 등)이 없습니다.\n"
                                "외부에서 가져온 기획은 직접 수정하세요.")
            return
        if not messagebox.askyesno("AI 재생성", "Gemini API를 다시 호출해 기획을 새로 생성합니다.\n"
                                   "현재 기획 내용은 덮어씌워집니다. 계속할까요?"):
            return
        cfg = dict(self.cfg)

        def work(p):
            p["plan"] = utils.generate_plan_gemini(inputs, utils.gemini_api_key(cfg), cfg["gemini_model"])
            p["source"] = "ai"
            utils.set_status(p, "plan", "done", "AI 재생성")
            utils.save_shooting_guide(p)

        self.run_step("plan", "AI 기획 재생성", work)

    def export_plan(self):
        if not self.require_project():
            return
        path = filedialog.asksaveasfilename(defaultextension=".json", filetypes=[("JSON", "*.json")],
                                            initialfile=f"{self.project['name']}_plan.json")
        if path:
            with open(path, "w", encoding="utf-8") as fp:
                json.dump(self.collect_plan(), fp, ensure_ascii=False, indent=2)
            self.log(f"기획 내보내기: {path}")

    # ------------------------------------------------------------ ② 촬영 가이드
    def build_guide_tab(self, f):
        bar = ttk.Frame(f)
        bar.pack(fill="x", **PAD)
        ttk.Button(bar, text="가이드 파일 열기", command=self.open_guide).pack(side="left", padx=2)
        ttk.Label(bar, text="기획을 수정하면 가이드가 자동으로 갱신됩니다.").pack(side="left", padx=8)
        self.guide_text = tk.Text(f, wrap="word", state="disabled")
        self.guide_text.pack(fill="both", expand=True, **PAD)

    def show_guide(self):
        self.guide_text.configure(state="normal")
        self.guide_text.delete("1.0", "end")
        if self.project:
            self.guide_text.insert("1.0", utils.build_shooting_guide(self.project))
        self.guide_text.configure(state="disabled")

    def open_guide(self):
        if self.require_project():
            self.flush_plan()
            self.guarded(lambda: utils.open_path(utils.save_shooting_guide(self.project)))

    # ------------------------------------------------------------ ③ 촬영 영상
    def build_videos_tab(self, f):
        bar = ttk.Frame(f)
        bar.pack(fill="x", **PAD)
        ttk.Label(bar, text="촬영 방식").pack(side="left")
        self.video_type = ttk.Combobox(bar, values=utils.VIDEO_TYPES, state="readonly", width=18)
        self.video_type.current(0)
        self.video_type.pack(side="left", padx=4)
        ttk.Button(bar, text="영상 추가...", command=self.add_videos).pack(side="left", padx=2)
        ttk.Button(bar, text="목록에서 제거", command=self.remove_video).pack(side="left", padx=2)
        bar2 = ttk.Frame(f)
        bar2.pack(fill="x", padx=6)
        ttk.Button(bar2, text="▲", command=lambda: self.move_video(-1)).pack(side="left", padx=2)
        ttk.Button(bar2, text="▼", command=lambda: self.move_video(1)).pack(side="left", padx=2)
        ttk.Button(bar2, text="유형 변경", command=self.change_video_type).pack(side="left", padx=2)
        ttk.Button(bar2, text="메모", command=self.edit_video_memo).pack(side="left", padx=2)
        ttk.Button(bar2, text="재생", command=self.play_video).pack(side="left", padx=2)
        cols = ("no", "type", "duration", "size", "memo", "path")
        self.video_tree = ttk.Treeview(f, columns=cols, show="headings")
        for col, text, width in (("no", "순서", 40), ("type", "촬영 방식", 120), ("duration", "길이", 60),
                                 ("size", "해상도", 90), ("memo", "메모(장면)", 150), ("path", "경로", 500)):
            self.video_tree.heading(col, text=text)
            self.video_tree.column(col, width=width, stretch=col == "path")
        self.video_tree.pack(fill="both", expand=True, **PAD)
        ttk.Label(f, text="※ 원본 파일은 복사·수정하지 않고 경로만 저장합니다.\n   목록 순서대로 CapCut 영상 트랙에 배치됩니다.").pack(anchor="w", **PAD)

    def show_videos(self):
        self.video_tree.delete(*self.video_tree.get_children())
        if not self.project:
            return
        for i, v in enumerate(self.project["videos"]):
            missing = "" if os.path.exists(v["path"]) else "  [파일 없음]"
            self.video_tree.insert("", "end", iid=str(i), values=(
                i + 1, v["type"], f"{v['duration']:.1f}s", f"{v['width']}x{v['height']}", v.get("memo", ""),
                v["path"] + missing))

    def selected_video(self):
        sel = self.video_tree.selection()
        return int(sel[0]) if sel else None

    def save_videos(self, select=None):
        utils.update_videos_status(self.project)
        utils.save_project(self.project)
        self.show_videos()
        self.show_status()
        self.refresh_list()
        if select is not None and self.video_tree.exists(str(select)):
            self.video_tree.selection_set(str(select))

    def add_videos(self):
        if not self.require_project():
            return
        paths = filedialog.askopenfilenames(title="촬영 영상 선택", filetypes=[
            ("영상", " ".join("*" + e for e in utils.VIDEO_EXTS)), ("모든 파일", "*.*")])
        if not paths:
            return
        vtype = self.video_type.get()
        cfg = dict(self.cfg)

        def work(p):
            return utils.add_videos(p, list(paths), vtype, cfg)

        self.run_step("videos", "촬영 영상 등록", work, lambda n: self.log(f"{n}개 영상 등록"))

    def remove_video(self):
        idx = self.selected_video()
        if idx is not None and messagebox.askyesno("제거", "목록에서 제거할까요? (원본 파일은 삭제되지 않습니다)"):
            del self.project["videos"][idx]
            self.save_videos()

    def move_video(self, delta):
        idx = self.selected_video()
        vids = self.project["videos"] if self.project else []
        if idx is None or not 0 <= idx + delta < len(vids):
            return
        vids[idx], vids[idx + delta] = vids[idx + delta], vids[idx]
        self.save_videos(idx + delta)

    def change_video_type(self):
        idx = self.selected_video()
        if idx is not None:
            self.project["videos"][idx]["type"] = self.video_type.get()
            self.save_videos(idx)

    def edit_video_memo(self):
        idx = self.selected_video()
        if idx is None:
            return
        memo = simpledialog.askstring("메모", "메모(예: 장면 2~3):",
                                      initialvalue=self.project["videos"][idx].get("memo", ""), parent=self.root)
        if memo is not None:
            self.project["videos"][idx]["memo"] = memo
            self.save_videos(idx)

    def play_video(self):
        idx = self.selected_video()
        if idx is not None:
            self.guarded(utils.open_path, self.project["videos"][idx]["path"])

    # ------------------------------------------------------------ ④ 나레이션
    def build_narration_tab(self, f):
        tts = ttk.LabelFrame(f, text="A. Edge-TTS (AI 대본 → 음성)")
        tts.pack(fill="x", **PAD)
        ttk.Label(tts, text="목소리").grid(row=0, column=0, **PAD)
        self.voice_var = tk.StringVar(value=self.cfg["tts_voice"])
        ttk.Combobox(tts, textvariable=self.voice_var, values=utils.KOREAN_VOICES, width=32).grid(
            row=0, column=1, columnspan=5, sticky="w", **PAD)
        ttk.Label(tts, text="속도(%)").grid(row=1, column=0, **PAD)
        self.rate_var = tk.IntVar(value=self.cfg["tts_rate"])
        ttk.Spinbox(tts, from_=-50, to=100, increment=5, textvariable=self.rate_var, width=6).grid(row=1, column=1, **PAD)
        ttk.Label(tts, text="높낮이(Hz)").grid(row=1, column=2, **PAD)
        self.pitch_var = tk.IntVar(value=self.cfg["tts_pitch"])
        ttk.Spinbox(tts, from_=-50, to=50, increment=5, textvariable=self.pitch_var, width=6).grid(row=1, column=3, **PAD)
        ttk.Label(tts, text="장면 간격(초)").grid(row=1, column=4, **PAD)
        self.gap_var = tk.DoubleVar(value=self.cfg["tts_scene_gap"])
        ttk.Spinbox(tts, from_=0, to=2, increment=0.1, textvariable=self.gap_var, width=5).grid(row=1, column=5, **PAD)
        ttk.Button(tts, text="TTS 생성 (MP3 + 자막)", command=self.generate_tts).grid(
            row=2, column=0, columnspan=6, sticky="w", **PAD)

        rec = ttk.LabelFrame(f, text="B. 직접 녹음 (MP3/WAV 업로드 → Whisper 자막)")
        rec.pack(fill="x", **PAD)
        self.rec_var = tk.StringVar()
        rec.columnconfigure(0, weight=1)
        ttk.Entry(rec, textvariable=self.rec_var).grid(row=0, column=0, columnspan=3, sticky="ew", **PAD)
        ttk.Button(rec, text="파일 선택...", command=self.pick_recording).grid(row=0, column=3, **PAD)
        ttk.Label(rec, text="Whisper 모델").grid(row=1, column=0, sticky="e", **PAD)
        self.whisper_var = tk.StringVar(value=self.cfg["whisper_model"])
        ttk.Combobox(rec, textvariable=self.whisper_var, values=utils.WHISPER_MODELS, width=8,
                     state="readonly").grid(row=1, column=1, **PAD)
        ttk.Button(rec, text="음성 인식 (SRT 생성)", command=self.transcribe).grid(
            row=1, column=2, columnspan=2, sticky="e", **PAD)

        cur = ttk.LabelFrame(f, text="현재 나레이션")
        cur.pack(fill="both", expand=True, **PAD)
        self.narr_info = ttk.Label(cur, text="", justify="left")
        self.narr_info.pack(anchor="w", **PAD)
        bar = ttk.Frame(cur)
        bar.pack(fill="x", **PAD)
        ttk.Button(bar, text="음성 재생", command=lambda: self.project and self.guarded(
            utils.open_path, self.project["narration"].get("audio_path"))).pack(side="left", padx=2)
        ttk.Button(bar, text="자막 저장", command=self.save_srt).pack(side="left", padx=2)
        ttk.Label(bar, text="SRT 수정 후 [자막 저장]").pack(side="left", padx=8)
        self.srt_text = tk.Text(cur, wrap="word", height=10)
        self.srt_text.pack(fill="both", expand=True, **PAD)

    def show_narration(self):
        self.srt_text.delete("1.0", "end")
        if not self.project:
            self.narr_info.configure(text="")
            return
        n = self.project["narration"]
        method = {"tts": "Edge-TTS", "record": "직접 녹음"}.get(n.get("method"), "없음")
        self.narr_info.configure(text=f"방식: {method}   길이: {float(n.get('duration') or 0):.1f}초\n"
                                      f"음성: {n.get('audio_path') or '-'}\n자막: {n.get('srt_path') or '-'}")
        if n.get("method") == "record":
            self.rec_var.set(n.get("source_audio", ""))
        if n.get("method") == "tts":
            self.voice_var.set(n.get("voice") or self.cfg["tts_voice"])
            self.rate_var.set(n.get("rate", 0))
            self.pitch_var.set(n.get("pitch", 0))
        srt = n.get("srt_path")
        if srt and os.path.exists(srt):
            with open(srt, "r", encoding="utf-8-sig") as fp:
                self.srt_text.insert("1.0", fp.read())

    def confirm_redo(self, step, what):
        if self.project["status"][step]["state"] == "done":
            return messagebox.askyesno("다시 실행", f"이미 완료된 {what} 단계입니다. 다시 실행할까요?")
        return True

    def generate_tts(self):
        if not self.require_project() or not self.confirm_redo("narration", "나레이션"):
            return
        try:
            voice, rate, pitch, gap = self.voice_var.get(), int(self.rate_var.get()), int(self.pitch_var.get()), float(self.gap_var.get())
        except (tk.TclError, ValueError):
            messagebox.showerror("입력 오류", "속도/높낮이/간격은 숫자로 입력하세요.")
            return
        self.cfg.update({"tts_voice": voice, "tts_rate": rate, "tts_pitch": pitch, "tts_scene_gap": gap})
        self.guarded(utils.save_config, self.cfg)
        cfg = dict(self.cfg)
        self.run_step("narration", "Edge-TTS 생성",
                      lambda p: utils.generate_tts(p, cfg, voice, rate, pitch, gap, self.log))

    def pick_recording(self):
        path = filedialog.askopenfilename(title="녹음 파일 선택", filetypes=[
            ("오디오", " ".join("*" + e for e in utils.AUDIO_EXTS)), ("모든 파일", "*.*")])
        if path:
            self.rec_var.set(path)

    def transcribe(self):
        if not self.require_project():
            return
        path = self.rec_var.get().strip()
        if not path or not os.path.exists(path):
            messagebox.showerror("파일 없음", "녹음 파일을 선택하세요.")
            return
        if not self.confirm_redo("narration", "나레이션"):
            return
        model = self.whisper_var.get()
        self.cfg["whisper_model"] = model
        self.guarded(utils.save_config, self.cfg)
        cfg = dict(self.cfg)
        self.run_step("narration", "Whisper 음성 인식",
                      lambda p: utils.transcribe_recording(p, cfg, path, model, self.log))

    def save_srt(self):
        if not self.require_project():
            return
        srt = self.project["narration"].get("srt_path")
        if not srt:
            messagebox.showinfo("자막 없음", "먼저 나레이션을 생성하세요.")
            return
        text = self.srt_text.get("1.0", "end")
        cues = utils.parse_srt_text(text)
        blocks = [b for b in re.split(r"\n\s*\n", text.replace("\r\n", "\n").strip()) if b.strip()]
        if not cues or len(cues) != len(blocks):
            messagebox.showerror("형식 오류", f"SRT 형식을 확인하세요. (구간 {len(blocks)}개 중 {len(cues)}개만 인식됨)\n"
                                 "저장하지 않았습니다.")
            return
        if self.guarded(utils.write_srt, cues, srt) is None:
            self.log(f"자막 저장: {len(cues)}개 구간")

    # ------------------------------------------------------------ ⑤ CapCut
    def build_capcut_tab(self, f):
        box = ttk.LabelFrame(f, text="CapCut 템플릿 → 프로젝트 초안 생성 (pyCapCut)")
        box.pack(fill="x", **PAD)
        ttk.Label(box, text="템플릿(templates/)").grid(row=0, column=0, sticky="w", **PAD)
        self.template_var = tk.StringVar()
        self.template_combo = ttk.Combobox(box, textvariable=self.template_var, state="readonly", width=40)
        self.template_combo.grid(row=0, column=1, sticky="w", **PAD)
        tbar = ttk.Frame(box)
        tbar.grid(row=1, column=0, columnspan=2, sticky="w", **PAD)
        ttk.Button(tbar, text="새로고침", command=self.refresh_templates).pack(side="left", padx=2)
        ttk.Button(tbar, text="템플릿 점검", command=self.inspect_template).pack(side="left", padx=2)
        ttk.Button(tbar, text="templates 폴더 열기",
                   command=lambda: self.guarded(utils.open_path, utils.TEMPLATES_DIR)).pack(side="left", padx=2)
        ttk.Button(tbar, text="CapCut 초안 생성", command=self.create_capcut).pack(side="left", padx=12)
        ph = (f"템플릿 텍스트에 제목 {self.cfg['placeholder_title']}, 배지 {self.cfg['placeholder_badge']}, "
              f"자막 {self.cfg['placeholder_subtitle']} 를 넣어 두면 해당 텍스트만 교체되고 디자인은 유지됩니다.")
        ttk.Label(box, text=ph, wraplength=640).grid(row=2, column=0, columnspan=5, sticky="w", **PAD)

        res = ttk.LabelFrame(f, text="생성된 CapCut 초안")
        res.pack(fill="both", expand=True, **PAD)
        self.capcut_info = ttk.Label(res, text="", justify="left")
        self.capcut_info.pack(anchor="w", **PAD)
        bar = ttk.Frame(res)
        bar.pack(fill="x", **PAD)
        ttk.Button(bar, text="초안 폴더 열기", command=lambda: self.project and self.guarded(
            utils.open_path, self.project["capcut"].get("draft_path"))).pack(side="left", padx=2)
        ttk.Button(bar, text="CapCut 실행", command=self.launch_capcut).pack(side="left", padx=2)
        guide = ("CapCut을 실행(이미 실행 중이면 재시작)하면 초안 목록에 표시됩니다.\n"
                 "CapCut에서 디자인을 확인·수정한 뒤, 오디오를 끄고 MP4(1080x1920)로 내보낸 다음 ⑥ 단계에서 선택하세요.")
        ttk.Label(res, text=guide, justify="left", wraplength=640).pack(anchor="w", **PAD)
        self.inspect_text = tk.Text(res, height=8, state="disabled")
        self.inspect_text.pack(fill="both", expand=True, **PAD)
        self.refresh_templates()

    def refresh_templates(self):
        names = utils.list_templates()
        self.template_combo.configure(values=names)
        if self.template_var.get() not in names:
            self.template_var.set(names[0] if names else "")

    def show_capcut(self):
        if not self.project:
            self.capcut_info.configure(text="")
            return
        c = self.project["capcut"]
        if c.get("template") and c["template"] in utils.list_templates():
            self.template_var.set(c["template"])
        exists = "" if not c.get("draft_path") or os.path.isdir(c["draft_path"]) else "  [폴더 없음]"
        self.capcut_info.configure(text=f"템플릿: {c.get('template') or '-'}\n초안 이름: {c.get('draft_name') or '-'}\n"
                                        f"경로: {c.get('draft_path') or '-'}{exists}")

    def inspect_template(self):
        name = self.template_var.get()
        if not name:
            messagebox.showinfo("템플릿 없음", "templates/ 폴더에 CapCut 초안 폴더를 복사해 두세요.")
            return
        text = self.guarded(utils.inspect_template, name, self.cfg)
        if text:
            self.inspect_text.configure(state="normal")
            self.inspect_text.delete("1.0", "end")
            self.inspect_text.insert("1.0", text)
            self.inspect_text.configure(state="disabled")

    def create_capcut(self):
        if not self.require_project():
            return
        name = self.template_var.get()
        if not name:
            messagebox.showinfo("템플릿 없음", "templates/ 폴더에 CapCut 초안 폴더를 복사한 뒤 [새로고침]을 누르세요.")
            return
        c = self.project["capcut"]
        overwrite = False
        if c.get("created_by_app") and c.get("draft_path") and os.path.isdir(c["draft_path"]):
            ans = messagebox.askyesnocancel(
                "CapCut 초안 다시 만들기",
                f"이미 생성된 초안이 있습니다:\n{c['draft_path']}\n\n"
                "[예] 기존 초안을 덮어쓰기 (CapCut에서 수정한 내용은 사라집니다)\n[아니요] 새 이름으로 추가 생성\n[취소] 중단")
            if ans is None:
                return
            overwrite = ans
        cfg = dict(self.cfg)

        def work(p):
            return utils.create_capcut_draft(p, cfg, name, overwrite, self.log)

        def done(result):
            path, missing = result
            self.log(f"CapCut 초안: {path}")
            if missing:
                messagebox.showwarning("일부 교체 안 됨", f"템플릿에서 플레이스홀더를 찾지 못해 교체하지 않은 항목: {', '.join(missing)}")

        self.run_step("capcut", "CapCut 초안 생성", work, done)

    def launch_capcut(self):
        exe = self.cfg.get("capcut_exe_path", "")
        if not exe:
            local = os.environ.get("LOCALAPPDATA", "")
            exe = os.path.join(local, "CapCut", "Apps", "CapCut.exe") if local else ""
        self.guarded(utils.open_path, exe)

    # ------------------------------------------------------------ ⑥ 최종 합성
    def build_final_tab(self, f):
        box = ttk.LabelFrame(f, text="무음 영상 + 나레이션 → final_reel.mp4 (1080x1920, 배경음악 없음)")
        box.pack(fill="x", **PAD)
        ttk.Label(box, text="CapCut 출력 영상").grid(row=0, column=0, sticky="w", **PAD)
        self.silent_var = tk.StringVar()
        ttk.Entry(box, textvariable=self.silent_var, width=80).grid(row=0, column=1, **PAD)
        ttk.Button(box, text="파일 선택...", command=self.pick_silent).grid(row=0, column=2, **PAD)
        ttk.Label(box, text="나레이션").grid(row=1, column=0, sticky="w", **PAD)
        self.final_narr = ttk.Label(box, text="")
        self.final_narr.grid(row=1, column=1, sticky="w", **PAD)
        ttk.Button(box, text="최종 영상 합성", command=self.compose).grid(row=2, column=1, sticky="w", **PAD)
        res = ttk.LabelFrame(f, text="결과")
        res.pack(fill="x", **PAD)
        self.final_info = ttk.Label(res, text="")
        self.final_info.pack(anchor="w", **PAD)
        bar = ttk.Frame(res)
        bar.pack(fill="x", **PAD)
        ttk.Button(bar, text="영상 재생", command=lambda: self.project and self.guarded(
            utils.open_path, self.project["final"].get("output_path"))).pack(side="left", padx=2)
        ttk.Button(bar, text="출력 폴더 열기", command=lambda: self.project and self.guarded(
            utils.open_path, os.path.dirname(self.project["final"].get("output_path") or "") or utils.OUTPUT_DIR)
        ).pack(side="left", padx=2)
        ttk.Label(f, text="※ 배경음악은 넣지 않습니다. 인스타그램 업로드 시 직접 추가하세요.").pack(anchor="w", **PAD)

    def show_final(self):
        if not self.project:
            self.final_narr.configure(text="")
            self.final_info.configure(text="")
            return
        fin = self.project["final"]
        self.silent_var.set(fin.get("silent_video", ""))
        self.final_narr.configure(text=self.project["narration"].get("audio_path") or "(나레이션 단계 필요)")
        out = fin.get("output_path")
        self.final_info.configure(text=(out + ("" if os.path.exists(out) else "  [파일 없음]")) if out else "-")

    def pick_silent(self):
        path = filedialog.askopenfilename(title="CapCut에서 출력한 영상", filetypes=[
            ("영상", " ".join("*" + e for e in utils.VIDEO_EXTS)), ("모든 파일", "*.*")])
        if path:
            self.silent_var.set(path)

    def compose(self):
        if not self.require_project():
            return
        path = self.silent_var.get().strip()
        if not path or not os.path.exists(path):
            messagebox.showerror("파일 없음", "CapCut에서 출력한 영상을 선택하세요.")
            return
        out = self.project["final"].get("output_path")
        if out and os.path.exists(out) and not messagebox.askyesno("덮어쓰기", f"기존 최종 영상을 덮어쓸까요?\n{out}"):
            return
        cfg = dict(self.cfg)
        self.run_step("final", "최종 영상 합성", lambda p: utils.compose_final(p, cfg, path, self.log),
                      lambda out_path: self.log(f"최종 영상: {out_path}"))

    # ------------------------------------------------------------ 설정
    def build_settings_tab(self, f):
        self.setting_vars = {}
        rows = [
            ("gemini_api_key", "Gemini API 키", True), ("gemini_model", "Gemini 모델", False),
            ("ffmpeg_path", "ffmpeg 경로", False), ("ffprobe_path", "ffprobe 경로", False),
            ("capcut_drafts_dir", "CapCut 초안 폴더", False), ("capcut_exe_path", "CapCut 실행 파일(선택)", False),
            ("placeholder_title", "제목 플레이스홀더", False), ("placeholder_badge", "배지 플레이스홀더", False),
            ("placeholder_subtitle", "자막 플레이스홀더", False), ("video_track_index", "교체할 영상 트랙 번호(0=맨 아래)", False),
        ]
        for i, (key, label, secret) in enumerate(rows):
            ttk.Label(f, text=label).grid(row=i, column=0, sticky="w", **PAD)
            var = tk.StringVar(value=str(self.cfg.get(key, "")))
            ttk.Entry(f, textvariable=var, show="*" if secret else "").grid(row=i, column=1, sticky="ew", **PAD)
            self.setting_vars[key] = var
        f.columnconfigure(1, weight=1)
        self.fit_var = tk.BooleanVar(value=bool(self.cfg.get("fit_video_to_narration", True)))
        ttk.Checkbutton(f, text="CapCut 초안의 영상 길이를 나레이션에 맞춤", variable=self.fit_var).grid(
            row=len(rows), column=1, sticky="w", **PAD)
        ttk.Button(f, text="설정 저장", command=self.save_settings).grid(row=len(rows) + 1, column=1, sticky="w", **PAD)
        ttk.Label(f, text="API 키는 이 PC의 config.json 에만\n저장됩니다. (환경 변수 GEMINI_API_KEY 도 가능)").grid(
            row=len(rows) + 2, column=1, sticky="w", **PAD)

    def save_settings(self):
        for key, var in self.setting_vars.items():
            value = var.get().strip()
            if key == "video_track_index":
                try:
                    value = int(value or 0)
                except ValueError:
                    messagebox.showerror("입력 오류", "영상 트랙 번호는 숫자여야 합니다.")
                    return
            self.cfg[key] = value
        self.cfg["fit_video_to_narration"] = bool(self.fit_var.get())
        if self.guarded(utils.save_config, self.cfg) is None:
            utils.apply_tool_paths(self.cfg)
            self.log("설정 저장 완료")

    # ------------------------------------------------------------ 새 프로젝트
    def new_project_dialog(self):
        win = tk.Toplevel(self.root)
        win.title("새 프로젝트")
        scale = max(1.0, float(self.root.tk.call("tk", "scaling")) / (96 / 72))
        win.geometry(f"{min(int(820 * scale), self.root.winfo_screenwidth() - 40)}x"
                     f"{min(int(660 * scale), self.root.winfo_screenheight() - 80)}")
        win.transient(self.root)
        ttk.Label(win, text="프로젝트 이름(비우면 제목 사용)").pack(anchor="w", **PAD)
        name_var = tk.StringVar()
        ttk.Entry(win, textvariable=name_var, width=60).pack(anchor="w", **PAD)
        nb = ttk.Notebook(win)
        nb.pack(fill="both", expand=True, **PAD)

        # A. AI 기획
        ai = ttk.Frame(nb)
        nb.add(ai, text="A. AI 기획 생성")
        fields = [("topic", "콘텐츠 주제", None), ("target", "타깃 사용자", None),
                  ("length", "원하는 영상 길이", ["15초", "30초", "45초", "60초", "90초"]),
                  ("shooting", "촬영 방식", ["손 촬영", "PC 화면 녹화", "스마트폰 화면 녹화", "자료 화면", "혼합 촬영"]),
                  ("style", "콘텐츠 스타일", ["정보형", "튜토리얼", "리뷰", "브이로그", "유머"])]
        input_vars = {}
        for i, (key, label, options) in enumerate(fields):
            ttk.Label(ai, text=label).grid(row=i * 2, column=0, sticky="w", padx=6, pady=(8, 0))
            var = tk.StringVar()
            w = ttk.Combobox(ai, textvariable=var, values=options, width=70) if options else ttk.Entry(ai, textvariable=var, width=72)
            w.grid(row=i * 2, column=1, sticky="w", padx=6, pady=(8, 0))
            ttk.Label(ai, text=f"예) {utils.EXAMPLE_INPUTS[key]}", foreground="gray").grid(row=i * 2 + 1, column=1, sticky="w", padx=6)
            input_vars[key] = var

        def fill_example():
            for k, v in input_vars.items():
                if not v.get():
                    v.set(utils.EXAMPLE_INPUTS[k])

        def generate():
            inputs = {k: v.get().strip() for k, v in input_vars.items()}
            if not inputs["topic"]:
                messagebox.showerror("입력 필요", "콘텐츠 주제를 입력하세요.", parent=win)
                return
            cfg = dict(self.cfg)

            def work():
                plan = utils.generate_plan_gemini(inputs, utils.gemini_api_key(cfg), cfg["gemini_model"])
                return utils.create_project(name_var.get().strip() or plan["title"], "ai", inputs, plan)

            def done(project):
                if win.winfo_exists():
                    win.destroy()
                self.refresh_list()
                self.open_project(project["id"])

            self.run_task("AI 기획 생성 (Gemini)", work, done)

        bar = ttk.Frame(ai)
        bar.grid(row=len(fields) * 2, column=1, sticky="w", padx=6, pady=12)
        ttk.Button(bar, text="예시로 채우기", command=fill_example).pack(side="left", padx=2)
        ttk.Button(bar, text="AI 기획 생성 (Gemini 1회 호출)", command=generate).pack(side="left", padx=2)

        # B. 기존 기획 가져오기
        imp = ttk.Frame(nb)
        nb.add(imp, text="B. 기존 기획 가져오기")
        ttk.Label(imp, text="1) 기획 텍스트를 붙여넣거나 JSON 파일을 불러오세요. (예: '제목: ...', '장면 1', '나레이션: ...', '자막: ...')").pack(anchor="w", **PAD)
        src_text = tk.Text(imp, height=10, wrap="word")
        src_text.pack(fill="both", expand=True, **PAD)
        bar2 = ttk.Frame(imp)
        bar2.pack(fill="x", **PAD)
        ttk.Label(imp, text="2) 변환 결과를 확인·수정한 뒤 저장하세요.").pack(anchor="w", **PAD)
        out_text = tk.Text(imp, height=12, wrap="none")
        out_text.pack(fill="both", expand=True, **PAD)

        def load_file():
            path = filedialog.askopenfilename(parent=win, filetypes=[("JSON / 텍스트", "*.json *.txt *.md"), ("모든 파일", "*.*")])
            if path:
                with open(path, "r", encoding="utf-8-sig") as fp:
                    src_text.delete("1.0", "end")
                    src_text.insert("1.0", fp.read())
                convert()

        def convert():
            try:
                plan = utils.parse_plan_text(src_text.get("1.0", "end"))
            except Exception as e:  # noqa: BLE001
                messagebox.showerror("변환 실패", str(e), parent=win)
                return
            out_text.delete("1.0", "end")
            out_text.insert("1.0", json.dumps(plan, ensure_ascii=False, indent=2))

        def save_import():
            raw = out_text.get("1.0", "end").strip()
            if not raw:
                convert()
                raw = out_text.get("1.0", "end").strip()
                if not raw:
                    return
            try:
                plan = utils.normalize_plan(json.loads(raw))
            except ValueError as e:
                messagebox.showerror("JSON 오류", f"변환 결과 JSON을 확인하세요: {e}", parent=win)
                return
            if not plan["scenes"] and not plan["script"]:
                messagebox.showerror("내용 없음", "장면 또는 대본이 필요합니다.", parent=win)
                return
            try:
                project = utils.create_project(name_var.get().strip() or plan["title"], "import", {}, plan)
            except OSError as e:
                messagebox.showerror("저장 실패", str(e), parent=win)
                return
            win.destroy()
            self.refresh_list()
            self.open_project(project["id"])

        ttk.Button(bar2, text="JSON/텍스트 파일 불러오기", command=load_file).pack(side="left", padx=2)
        ttk.Button(bar2, text="변환 미리보기", command=convert).pack(side="left", padx=2)
        ttk.Button(bar2, text="프로젝트로 저장", command=save_import).pack(side="left", padx=2)

    # ------------------------------------------------------------ 종료
    def on_close(self):
        if self.busy and not messagebox.askyesno("종료", "작업이 진행 중입니다. 종료할까요? (진행 중 작업은 저장되지 않습니다)"):
            return
        self.flush_plan()
        self.root.destroy()


def main():
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista")
    except tk.TclError:
        pass
    from tkinter import font as tkfont
    line = tkfont.nametofont("TkDefaultFont").metrics("linespace")
    ttk.Style().configure("Treeview", rowheight=int(line * 1.4))
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
