"""Extended Agent K Ecosystem tools: screen_vision, code_project_manager, doc_studio, scheduler_tool, and adb_bridge."""

from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Literal

from langchain_core.messages import HumanMessage
from langchain_core.tools import tool
from langchain_google_genai import ChatGoogleGenerativeAI
from PIL import Image

from agent.memory import BASE_DIR, list_reminders
from agent.safety import is_blocked_command, resolve_safe_path
from scheduler_service import cancel_reminder, schedule_reminder


def _capture_screen_for_vision() -> tuple[str, int, int] | None:
    """Capture full screen via mss, resize up to 1440px wide, and return (base64_jpeg, orig_w, orig_h)."""
    try:
        import mss

        with mss.mss() as sct:
            mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            raw = sct.grab(mon)
            orig_w, orig_h = raw.size
            img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
            if img.width > 1440:
                ratio = 1440.0 / img.width
                img = img.resize((1440, max(1, int(img.height * ratio))), Image.Resampling.BILINEAR)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=80)
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            return b64, orig_w, orig_h
    except Exception:
        return None


@tool
def screen_vision(
    question: str = "Describe everything visible on screen, any IDE/terminal errors, and exact UI button/element coordinates.",
) -> str:
    """Capture the Windows desktop monitor with mss and analyze it with Gemini multimodal vision.

    Args:
        question: What to inspect on screen (e.g., VS Code errors, button coordinates to click, error dialogs).
    """
    captured = _capture_screen_for_vision()
    if not captured:
        return "Screen vision unavailable: could not capture desktop display (screen may be locked or detached)."

    b64_jpeg, screen_w, screen_h = captured
    from agent.brain import (
        advance_active_api_key,
        build_model_candidates,
        extract_text_from_content,
        get_rotated_api_keys,
        is_key_rotation_error,
    )

    rotated_keys = get_rotated_api_keys()
    if not rotated_keys:
        return "Screen vision error: No Gemini API keys configured."

    prompt = (
        f"Screen resolution is {screen_w}x{screen_h} pixels (origin 0,0 top-left).\n"
        f"User inspection request: {question}\n\n"
        "Respond clearly with:\n"
        "1. Visible active window(s) and key text / errors (especially VS Code / terminal tracebacks).\n"
        "2. Exact clickable UI targets or suggested fixes, including estimated (x, y) coordinates scaled to "
        f"{screen_w}x{screen_h} when clicking would help `desktop_controller`."
    )
    msg = HumanMessage(
        content=[
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64_jpeg}"}},
        ]
    )

    last_err = "Vision model failed."
    for model_name in build_model_candidates():
        if model_name.lower().startswith("gemma"):
            continue
        for key_idx, api_key in rotated_keys:
            try:
                llm = ChatGoogleGenerativeAI(model=model_name, google_api_key=api_key, timeout=20)
                resp = llm.invoke([msg])
                text = extract_text_from_content(resp.content)
                if text:
                    return f"[Screen {screen_w}x{screen_h}]\n{text}"
            except Exception as exc:
                last_err = str(exc)
                if is_key_rotation_error(None, last_err):
                    advance_active_api_key(key_idx, len(rotated_keys))
                    continue
                break
    return f"Screen vision failed: {last_err}"


@tool
def code_project_manager(
    action: Literal["scaffold", "write_file", "read_file", "run", "git"],
    project_path: str = ".",
    template: Literal["python", "c", "web"] = "python",
    file_path: str = "",
    content: str = "",
    command_or_args: str = "",
) -> str:
    """Scaffold Python/C/web coding projects, edit source files, compile/run code, and run Git commands.

    Args:
        action: 'scaffold', 'write_file', 'read_file', 'run', or 'git'.
        project_path: Target project directory (relative to workspace or inside Desktop/Documents).
        template: Project starter type when action='scaffold' ('python', 'c', or 'web').
        file_path: Relative file path inside project_path for 'write_file', 'read_file', or 'run'.
        content: File source code when action='write_file', or commit message for 'git' commit.
        command_or_args: Subcommand/args for 'run' (e.g., 'main.py') or 'git' (e.g., 'init', 'status', 'add .', 'commit -m \"msg\"', 'push -u origin main').
    """
    act = (action or "run").strip().lower()
    try:
        proj_dir = resolve_safe_path(project_path or ".", allow_protected=False)
    except PermissionError as err:
        return str(err)

    try:
        if act == "scaffold":
            proj_dir.mkdir(parents=True, exist_ok=True)
            tmpl = (template or "python").lower()
            created: list[str] = []
            if tmpl == "python":
                main_py = proj_dir / "main.py"
                if not main_py.exists():
                    main_py.write_text(
                        'def main() -> None:\n    print("Hello from Agent K Python project!")\n\n\nif __name__ == "__main__":\n    main()\n',
                        encoding="utf-8",
                    )
                    created.append("main.py")
            elif tmpl == "c":
                main_c = proj_dir / "main.c"
                if not main_c.exists():
                    main_c.write_text(
                        '#include <stdio.h>\n\nint main(void) {\n    printf("Hello from Agent K C project!\\n");\n    return 0;\n}\n',
                        encoding="utf-8",
                    )
                    created.append("main.c")
            elif tmpl == "web":
                files = {
                    "index.html": '<!DOCTYPE html>\n<html lang="en">\n<head>\n  <meta charset="UTF-8" />\n  <title>Agent K App</title>\n  <link rel="stylesheet" href="style.css" />\n</head>\n<body>\n  <h1>Hello from Agent K!</h1>\n  <script src="app.js"></script>\n</body>\n</html>\n',
                    "style.css": "body { font-family: system-ui, sans-serif; padding: 2rem; background: #0f172a; color: #f8fafc; }\n",
                    "app.js": 'console.log("Agent K web starter loaded");\n',
                }
                for name, body in files.items():
                    fp = proj_dir / name
                    if not fp.exists():
                        fp.write_text(body, encoding="utf-8")
                        created.append(name)
            readme = proj_dir / "README.md"
            if not readme.exists():
                readme.write_text(f"# {proj_dir.name}\n\nScaffolded by Agent K ({tmpl}).\n", encoding="utf-8")
                created.append("README.md")
            return f"Scaffolded {tmpl} project at {proj_dir}. Created: {', '.join(created) or 'already populated'}"

        if act == "write_file":
            rel = (file_path or "").strip()
            if not rel:
                return "Please specify file_path."
            target = resolve_safe_path(str(proj_dir / rel), allow_protected=False)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            return f"Wrote {len(content)} bytes to {target}"

        if act == "read_file":
            rel = (file_path or "").strip()
            if not rel:
                return "Please specify file_path."
            target = resolve_safe_path(str(proj_dir / rel), allow_protected=False)
            if not target.is_file():
                return f"File not found: {target}"
            return target.read_text(encoding="utf-8", errors="replace")[:8000]

        if act == "run":
            if not proj_dir.exists():
                return f"Project folder does not exist: {proj_dir}"
            arg = (command_or_args or file_path or "").strip()
            blocked = is_blocked_command(arg) if arg else None
            if blocked:
                return f"Refused: {blocked}"

            target_file = proj_dir / arg if arg and (proj_dir / arg).is_file() else None
            if target_file and target_file.suffix.lower() == ".py":
                py_exe = str(BASE_DIR / "venv" / "Scripts" / "python.exe")
                runner = py_exe if Path(py_exe).is_file() else "python"
                cmd = [runner, str(target_file)]
            elif target_file and target_file.suffix.lower() == ".c":
                gcc = shutil.which("gcc")
                if not gcc:
                    return "C compiler (`gcc`) not found on PATH. Install MinGW/GCC to compile C files."
                out_exe = target_file.with_suffix(".exe")
                comp = subprocess.run([gcc, str(target_file), "-o", str(out_exe)], cwd=str(proj_dir), capture_output=True, text=True, timeout=25)
                if comp.returncode != 0:
                    return f"GCC compile failed (exit {comp.returncode}):\n{comp.stderr[:3000]}"
                cmd = [str(out_exe)]
            elif arg:
                cmd = ["powershell", "-NoProfile", "-Command", arg]
            else:
                py_main = proj_dir / "main.py"
                if not py_main.is_file():
                    return "Specify file_path or command_or_args to run."
                py_exe = str(BASE_DIR / "venv" / "Scripts" / "python.exe")
                cmd = [py_exe if Path(py_exe).is_file() else "python", str(py_main)]

            res = subprocess.run(cmd, cwd=str(proj_dir), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
            out = [f"Exit code: {res.returncode}"]
            if res.stdout.strip():
                out.append(f"STDOUT:\n{res.stdout.strip()[:4000]}")
            if res.stderr.strip():
                out.append(f"STDERR:\n{res.stderr.strip()[:2500]}")
            return "\n".join(out)

        if act == "git":
            git_exe = shutil.which("git")
            if not git_exe:
                return "Git executable not found on PATH."
            proj_dir.mkdir(parents=True, exist_ok=True)
            sub = (command_or_args or "status").strip()
            if sub.lower().startswith("git "):
                sub = sub[4:].strip()
            if sub.lower().startswith("commit") and "-m" not in sub and content.strip():
                res = subprocess.run([git_exe, "commit", "-m", content.strip()], cwd=str(proj_dir), capture_output=True, text=True, timeout=30)
            else:
                res = subprocess.run(["powershell", "-NoProfile", "-Command", f"& '{git_exe}' {sub}"], cwd=str(proj_dir), capture_output=True, text=True, timeout=30)
            text = (res.stdout or "") + ("\n" + res.stderr if res.stderr else "")
            return f"Git exit {res.returncode}:\n{text.strip()[:4000]}"

        return f"Unsupported code_project_manager action: {action}"
    except Exception as exc:
        return f"Code project manager error: {exc}"


@tool
def doc_studio(
    action: Literal["read_pdf", "create_ppt", "create_notes"],
    path: str = "",
    title: str = "Agent K Presentation",
    content: str = "",
    slides_json: str = "",
) -> str:
    """Read local PDFs, create structured study notes (.md/.txt), or generate PowerPoint (.pptx) decks on Desktop/Documents.

    Args:
        action: 'read_pdf', 'create_ppt', or 'create_notes'.
        path: Target file path (relative to workspace or inside Desktop/Documents/Downloads; defaults to Desktop for new files).
        title: Title for the presentation or study notes.
        content: Markdown/text notes content, or fallback slide text formatted as 'Slide Title :: point 1 | point 2' per line.
        slides_json: Optional JSON array of slides: [{"title": "...", "bullets": ["...", "..."]}].
    """
    act = (action or "").strip().lower()
    try:
        if act == "read_pdf":
            target = resolve_safe_path(path, allow_protected=False)
            if not target.is_file():
                return f"PDF file not found: {target}"
            from pypdf import PdfReader

            reader = PdfReader(str(target))
            pages = []
            for idx, page in enumerate(reader.pages[:30], start=1):
                txt = (page.extract_text() or "").strip()
                if txt:
                    pages.append(f"--- Page {idx} ---\n{txt}")
            joined = "\n\n".join(pages)
            if not joined:
                return f"PDF '{target.name}' has {len(reader.pages)} page(s) but no extractable text."
            return f"PDF '{target.name}' ({len(reader.pages)} pages):\n\n{joined[:8000]}"

        if act == "create_notes":
            default_name = "".join(c if c.isalnum() or c in " _-" else "_" for c in (title or "Study_Notes")).strip().replace(" ", "_") + ".md"
            raw_dest = path.strip() or str(Path.home() / "Desktop" / default_name)
            target = resolve_safe_path(raw_dest, allow_protected=False)
            target.parent.mkdir(parents=True, exist_ok=True)
            body = f"# {title}\n\n{content.strip()}\n"
            target.write_text(body, encoding="utf-8")
            return f"Saved study notes to {target}"

        if act == "create_ppt":
            from pptx import Presentation
            from pptx.util import Pt

            default_name = "".join(c if c.isalnum() or c in " _-" else "_" for c in (title or "Agent_K_Deck")).strip().replace(" ", "_") + ".pptx"
            raw_dest = path.strip() or str(Path.home() / "Desktop" / default_name)
            if not raw_dest.lower().endswith(".pptx"):
                raw_dest += ".pptx"
            target = resolve_safe_path(raw_dest, allow_protected=False)
            target.parent.mkdir(parents=True, exist_ok=True)

            prs = Presentation()
            cover = prs.slides.add_slide(prs.slide_layouts[0])
            cover.shapes.title.text = title or "Presentation"
            if len(cover.placeholders) > 1:
                cover.placeholders[1].text = "Generated by Agent K"

            slides_spec: list[dict[str, object]] = []
            if slides_json.strip():
                try:
                    parsed = json.loads(slides_json)
                    if isinstance(parsed, list):
                        slides_spec = parsed
                except json.JSONDecodeError:
                    slides_spec = []

            if not slides_spec and content.strip():
                for line in content.strip().splitlines():
                    clean = line.strip()
                    if not clean:
                        continue
                    if "::" in clean:
                        s_title, _, raw_bullets = clean.partition("::")
                        bullets = [b.strip() for b in raw_bullets.split("|") if b.strip()]
                    else:
                        s_title, bullets = clean[:70], [clean]
                    slides_spec.append({"title": s_title.strip(), "bullets": bullets})

            if not slides_spec:
                slides_spec = [{"title": title, "bullets": ["Key point 1", "Key point 2"]}]

            for slide_data in slides_spec[:25]:
                slide = prs.slides.add_slide(prs.slide_layouts[1])
                slide.shapes.title.text = str(slide_data.get("title") or "Slide")
                tf = slide.placeholders[1].text_frame
                tf.clear()
                bullets = slide_data.get("bullets") or []
                if isinstance(bullets, str):
                    bullets = [bullets]
                for i, bullet in enumerate(bullets):
                    p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
                    p.text = str(bullet)
                    p.font.size = Pt(18)

            prs.save(str(target))
            return f"Generated PowerPoint presentation ({len(prs.slides)} slides) at {target}"

        return f"Unsupported doc_studio action: {action}"
    except Exception as exc:
        return f"Document studio error: {exc}"


@tool
def scheduler_tool(
    action: Literal["set", "list", "cancel"],
    message: str = "",
    when: str = "",
    reminder_id: str = "",
) -> str:
    """Schedule, list, or cancel proactive SQLite + APScheduler reminders that trigger Voice HUD alerts.

    Args:
        action: 'set', 'list', or 'cancel'.
        message: Reminder text (e.g., 'Time to study!').
        when: Trigger time when action='set' (e.g., 'at 5 PM', 'in 10 minutes', '17:30').
        reminder_id: Reminder ID when action='cancel'.
    """
    act = (action or "list").strip().lower()
    try:
        if act == "set":
            row = schedule_reminder(message, when)
            return f"Reminder scheduled for {row['run_at']}: '{row['message']}' (id: {row['id']})"
        if act == "list":
            items = list_reminders(status="pending")
            if not items:
                return "No pending reminders scheduled."
            return "\n".join(f"- [{r['run_at']}] {r['message']} (id: {r['id']})" for r in items)
        if act == "cancel":
            if not reminder_id.strip():
                return "Please specify reminder_id to cancel."
            cancel_reminder(reminder_id.strip())
            return f"Cancelled reminder {reminder_id}."
        return f"Unsupported scheduler_tool action: {action}"
    except Exception as exc:
        return f"Scheduler error: {exc}"


def _find_adb_executable() -> str | None:
    """Locate adb.exe on PATH or standard Windows Android SDK folders."""
    on_path = shutil.which("adb")
    if on_path:
        return on_path
    candidates = [
        Path(os.getenv("LOCALAPPDATA", "")) / "Android" / "Sdk" / "platform-tools" / "adb.exe",
        Path("C:/platform-tools/adb.exe"),
        Path("C:/Android/platform-tools/adb.exe"),
    ]
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


@tool
def adb_bridge(
    action: Literal["devices", "battery", "list_files", "pull", "shell"],
    target_path: str = "/sdcard/Download",
    local_dest: str = "",
    command: str = "",
) -> str:
    """Interact safely with a USB/Wi-Fi paired Android device via ADB (Android Debug Bridge).

    Args:
        action: 'devices', 'battery', 'list_files', 'pull', or 'shell'.
        target_path: Remote Android file or folder path (default '/sdcard/Download').
        local_dest: Destination path on PC inside Downloads/Desktop/workspace when action='pull'.
        command: ADB shell command when action='shell'.
    """
    adb = _find_adb_executable()
    if not adb:
        return (
            "Android Debug Bridge (`adb.exe`) was not found on this PC. "
            "Install Android SDK Platform-Tools (e.g., `winget install Google.PlatformTools`) and enable USB Debugging on your phone."
        )

    act = (action or "devices").strip().lower()
    try:
        if act == "devices":
            res = subprocess.run([adb, "devices", "-l"], capture_output=True, text=True, timeout=10)
            return res.stdout.strip() or res.stderr.strip() or "No devices output."

        if act == "battery":
            res = subprocess.run([adb, "shell", "dumpsys", "battery"], capture_output=True, text=True, timeout=10)
            out = (res.stdout or res.stderr).strip()
            return out[:2000] if res.returncode == 0 else f"ADB battery check failed: {out}"

        if act == "list_files":
            remote = (target_path or "/sdcard/Download").strip()
            res = subprocess.run([adb, "shell", "ls", "-la", remote], capture_output=True, text=True, timeout=12)
            return (res.stdout or res.stderr).strip()[:4000]

        if act == "pull":
            remote = (target_path or "").strip()
            if not remote:
                return "Specify remote Android file path in target_path."
            default_local = Path.home() / "Downloads" / Path(remote).name
            dest = resolve_safe_path(local_dest or str(default_local), allow_protected=False)
            dest.parent.mkdir(parents=True, exist_ok=True)
            res = subprocess.run([adb, "pull", remote, str(dest)], capture_output=True, text=True, timeout=30)
            if res.returncode != 0:
                return f"ADB pull failed: {(res.stderr or res.stdout).strip()}"
            return f"Pulled {remote} -> {dest}"

        if act == "shell":
            cmd = (command or "").strip()
            if not cmd:
                return "Specify ADB shell command."
            blocked = is_blocked_command(cmd)
            if blocked:
                return f"Refused: {blocked}"
            res = subprocess.run([adb, "shell", cmd], capture_output=True, text=True, timeout=15)
            return f"Exit {res.returncode}:\n{(res.stdout or res.stderr).strip()[:4000]}"

        return f"Unsupported adb_bridge action: {action}"
    except Exception as exc:
        return f"ADB bridge error: {exc}"
