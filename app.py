"""
RJ Download - Flet GUI for rj_download.py.

One codebase for Windows / macOS / Linux desktops and Android / iOS phones
(flet build). Reuses rj_download.py as a module - no subprocess, no CLI.

Run in development:
    uv run --python 3.12 --with flet --with radiojavanapi --with requests \
         --with curl_cffi app.py
Or double-click run_gui.bat (Windows dev helper).

Packaged releases are built by .github/workflows/release.yml (flet build).
"""
import asyncio
import json
import pathlib
import queue
import re
import sys
import threading
import types

import flet as ft

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import rj_download as rj  # noqa: E402

# Keep cached credentials somewhere writable everywhere: in packaged builds
# the bundled script directory may be read-only (PyInstaller temp dir), and
# on phones there is no "next to the script" at all.
rj.AUTH_FILE = pathlib.Path.home() / ".rj_auth.json"

PROGRESS_RE = re.compile(r"\[(\d+)/(\d+)\]")


class LogWriter:
    """sys.stdout stand-in: pushes text into a queue for the UI thread."""

    def __init__(self, q: queue.Queue):
        self.q = q

    def write(self, s):
        if s:
            self.q.put(s)
        return len(s)

    def flush(self):
        pass


def default_output_base() -> pathlib.Path:
    """Friendly default save location for typical users."""
    music = pathlib.Path.home() / "Music"
    if music.exists():
        return music
    return pathlib.Path.cwd()


def naming_for(url: str) -> str:
    if "/podcast/" in url or re.search(r"/song/", url):
        return "plain"
    if "/album/" in url or "/albums" in url:
        return "track"
    return "index"


class Downloader:
    def __init__(self, page: ft.Page):
        self.page = page
        self.log_q: queue.Queue = queue.Queue()
        self.cancel_event = threading.Event()
        self.worker_thread: threading.Thread | None = None
        self.last_output: pathlib.Path | None = None
        self.finished_state: str | None = None

        # Fields sit inside Rows: Row children use expand for horizontal
        # sizing only. A Column child with expand would stretch vertically
        # and leave a dead gap under the field.
        self.url = ft.TextField(
            label="Radio Javan link",
            hint_text="https://play.radiojavan.com/album/...",
            expand=True, border=ft.OutlineInputBorder(border_radius=10),
        )
        # The browse button lives INSIDE the field (suffix): Rows that mix a
        # full-width field with a button crush the button in flet 1.x. The
        # field sits in a Row with expand so it spans the full width without
        # the vertical stretch a bare Column child would get.
        self.folder = ft.TextField(
            label="Save to (leave empty to auto-name)",
            value=str(default_output_base()),
            expand=True, border=ft.OutlineInputBorder(border_radius=10),
            suffix=ft.IconButton(ft.Icons.CREATE_NEW_FOLDER,
                                 tooltip="Choose folder", on_click=self.browse),
        )
        self.email = ft.TextField(label="Email (library pages only)",
                                  border=ft.OutlineInputBorder(border_radius=10),
                                  expand=True)
        self.pwd = ft.TextField(label="Password", password=True,
                                can_reveal_password=True,
                                border=ft.OutlineInputBorder(border_radius=10),
                                expand=True)
        self.remember = ft.Checkbox(label="Remember login", value=True)

        self.status = ft.Text("Ready")
        self.progress = ft.ProgressBar(value=0, visible=False)
        # Fixed height keeps the log card visible while empty; a Row wrapper
        # with an expanding Container forces it to full width.
        self.log = ft.Column(scroll=ft.ScrollMode.AUTO, height=220, spacing=2)
        self.pick_folder = ft.FilePicker()

        # flet 1.x: ButtonStyle.shape takes an OutlinedBorder (not a
        # BorderRadius); passing a plain radius silently broke rendering.
        self.download_btn = ft.FilledButton(
            "Download", icon=ft.Icons.DOWNLOAD, on_click=self.start,
            style=ft.ButtonStyle(
                shape=ft.RoundedRectangleBorder(
                    radius=ft.BorderRadius.all(20))))
        self.cancel_btn = ft.OutlinedButton(
            "Cancel", icon=ft.Icons.CANCEL, on_click=self.cancel,
            disabled=True)
        self.open_btn = ft.TextButton(
            "Open output folder", icon=ft.Icons.FOLDER_OPEN,
            on_click=self.open_folder, disabled=True)

        # Flat layout on the page root: flet 1.x sizes Row children
        # correctly there (nested Columns distort expand). The URL sits in a
        # Row so its expand is horizontal only - no dead gap under it.
        page.add(
            ft.Row([
                ft.Icon(ft.Icons.MUSIC_NOTE, size=26,
                        color=ft.Colors.DEEP_PURPLE_200),
                ft.Text("RJ Download", size=22, weight=ft.FontWeight.BOLD),
            ], spacing=10),
            ft.Row([self.url]),
            ft.Row([self.folder]),
            ft.Container(
                content=ft.Column([
                    ft.Text("Login - only needed for /library/ pages "
                            "(e.g. liked songs)", size=12, color="#888"),
                    ft.Row([self.email, self.pwd], spacing=8),
                    self.remember,
                ], tight=True),
                border=ft.Border.all(width=1, color=ft.Colors.OUTLINE_VARIANT),
                border_radius=10, padding=12,
            ),
            ft.Row([self.download_btn, self.cancel_btn, self.open_btn],
                   spacing=8),
            self.progress,
            self.status,
            ft.Row([
                ft.Container(
                    content=self.log,
                    border=ft.Border.all(width=1, color=ft.Colors.OUTLINE_VARIANT),
                    border_radius=10, padding=10, expand=True,
                ),
            ]),
        )

        # flet 1.x registers services via page.services (not overlay).
        # Registered after page.add: an earlier registration raced the
        # initial client render and dropped later-added controls.
        page.services.append(self.pick_folder)

        # poll the log queue from the event loop (replaces the old Timer)
        page.run_task(self._poll_loop)

    # ---------- folder / open ----------

    async def browse(self, e):
        """flet 1.x: FilePicker.get_directory_path() returns the path.
        Desktop only - plain web pages have no folder dialog."""
        try:
            path = await self.pick_folder.get_directory_path(
                dialog_title="Choose output folder")
        except Exception:
            self.status.value = ("Folder picker is unavailable in a browser "
                                 "- type the path instead.")
            self.page.update()
            return
        if path:
            self.folder.value = path
            self.page.update()

    def open_folder(self, e):
        path = self.last_output
        if not path or not path.exists():
            return
        s = str(path)
        try:
            if sys.platform == "win32":
                import os
                os.startfile(s)
            elif sys.platform == "darwin":
                import subprocess
                subprocess.Popen(["open", s])
            else:
                import subprocess
                subprocess.Popen(["xdg-open", s])
        except Exception as ex:
            self.status.value = f"Could not open folder: {ex}"
            self.page.update()

    # ---------- actions ----------

    def start(self, e):
        url = self.url.value.strip()
        if not url:
            self.status.value = "Paste a Radio Javan link first."
            self.page.update()
            return
        if self.worker_thread and self.worker_thread.is_alive():
            return

        if "/library/" in url:
            email = self.email.value.strip()
            has_creds = (email and self.pwd.value) or rj.AUTH_FILE.exists()
            if not has_creds:
                self.status.value = (
                    "This is a library page - enter email/password above first.")
                self.page.update()
                return

        self.cancel_event.clear()
        self.download_btn.disabled = True
        self.cancel_btn.disabled = False
        self.open_btn.disabled = True
        self.progress.visible = True
        self.progress.value = 0
        self.status.value = "Working..."
        self.log.controls.clear()
        self.log.controls.append(ft.Text(f"URL: {url}", size=12))
        self.page.update()

        self.worker_thread = threading.Thread(
            target=self._run, args=(url,), daemon=True)
        self.worker_thread.start()

    def cancel(self, e):
        self.cancel_event.set()
        self.status.value = "Cancelling - stopping after the current track..."
        self.page.update()

    # ---------- worker ----------

    def _run(self, url):
        real_out, real_err = sys.stdout, sys.stderr
        sys.stdout = LogWriter(self.log_q)
        sys.stderr = sys.stdout
        try:
            import rj_download as rj_mod

            # feed GUI credentials to the script's login prompts
            email = self.email.value.strip()
            pwd = self.pwd.value or ""
            rj_mod.input = lambda *a, **k: email
            rj_mod.getpass = types.SimpleNamespace(
                getpass=lambda *a, **k: pwd)
            if self.remember.value and email and pwd:
                rj_mod.AUTH_FILE.write_text(
                    json.dumps({"email": email, "password": pwd}))

            title, items = rj_mod.fetch(url)

            out_arg = self.folder.value.strip()
            if out_arg:
                out = pathlib.Path(out_arg) / rj_mod.safe(title)
            else:
                out = default_output_base() / rj_mod.safe(title)

            self.log_q.put(f"\nStarting download: {len(items)} item(s)\n\n")
            rj_mod.download(title, items, out,
                            naming=naming_for(url),
                            cancel=self.cancel_event.is_set)

            self.last_output = out
            self.log_q.put("\nALL DONE.\n")
            self.finished_state = "done"
        except SystemExit:
            self.log_q.put("\nThe script stopped (see messages above).\n")
            self.finished_state = "error"
        except Exception:
            import traceback
            self.log_q.put("\n" + traceback.format_exc())
            self.finished_state = "error"
        finally:
            sys.stdout, sys.stderr = real_out, real_err

    def _finished(self, ok: bool):
        self.download_btn.disabled = False
        self.cancel_btn.disabled = True
        self.open_btn.disabled = not ok
        self.status.value = ("Done!" if ok
                             else "Stopped with errors - see log.")

    # ---------- log polling ----------

    async def _poll_loop(self):
        while True:
            self._poll()
            await asyncio.sleep(0.1)

    def _poll(self):
        # apply the worker's final state first, then drain the log
        if self.finished_state is not None:
            self._finished(self.finished_state == "done")
            self.finished_state = None
        text = ""
        try:
            while True:
                text += self.log_q.get_nowait()
        except queue.Empty:
            pass
        if not text:
            return
        for line in text.splitlines():
            self.log.controls.append(ft.Text(line, size=12, selectable=True))
            m = PROGRESS_RE.search(line)
            if m:
                cur, total = int(m.group(1)), int(m.group(2))
                if total > 0:
                    self.progress.value = min(cur / total, 1.0)
        # keep the log bounded
        if len(self.log.controls) > 500:
            self.log.controls = self.log.controls[-400:]
        try:
            self.page.update()
        except Exception:
            pass


def main(page: ft.Page):
    page.title = "RJ Download"
    page.theme_mode = ft.ThemeMode.DARK
    page.theme = ft.Theme(color_scheme_seed=ft.Colors.DEEP_PURPLE)
    page.padding = 20
    page.window.width = 720
    page.window.height = 820
    Downloader(page)


if __name__ == "__main__":
    ft.run(main)