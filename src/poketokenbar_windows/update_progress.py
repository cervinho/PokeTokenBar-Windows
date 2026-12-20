"""Small independent progress window for the Windows updater's non-Qt process."""
from __future__ import annotations

import os
import queue
import threading
from typing import Callable

from .localization import text


def run_with_progress(language: str, action: Callable[[Callable[[str], None]], int]) -> int:
    # Headless validation and machines without a usable desktop still recover normally.
    if os.name != "nt" or os.environ.get("QT_QPA_PLATFORM") == "offscreen":
        return action(lambda _phase: None)
    window = None
    try:
        import tkinter as tk
        from tkinter import ttk

        window = tk.Tk()
        window.title(f"PokeTokenBar · {text(language, 'update_install')}")
        window.resizable(False, False)
        window.protocol("WM_DELETE_WINDOW", lambda: None)
        frame = ttk.Frame(window, padding=18)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=text(language, "update_progress_title"), font=("Segoe UI", 13, "bold")).pack(anchor="w")
        status = ttk.Label(frame, text=text(language, "update_waiting"), wraplength=360)
        status.pack(anchor="w", pady=(12, 8))
        bar = ttk.Progressbar(frame, mode="indeterminate", length=360)
        bar.pack(fill="x")
        bar.start(16)
        ttk.Label(frame, text=text(language, "update_progress_detail"), wraplength=360).pack(anchor="w", pady=(10, 0))
        window.update_idletasks()
        width, height = window.winfo_reqwidth(), window.winfo_reqheight()
        x = max(0, (window.winfo_screenwidth() - width) // 2)
        y = max(0, (window.winfo_screenheight() - height) // 2)
        window.geometry(f"{width}x{height}+{x}+{y}")
    except Exception:
        if window is not None:
            window.destroy()
        return action(lambda _phase: None)

    messages: queue.SimpleQueue[str] = queue.SimpleQueue()
    result: list[int] = []
    finished = threading.Event()

    def worker() -> None:
        try:
            result.append(action(messages.put))
        finally:
            finished.set()

    thread = threading.Thread(target=worker, name="poketokenbar-installer")
    thread.start()

    def refresh() -> None:
        try:
            while True:
                status.configure(text=text(language, messages.get_nowait()))
        except queue.Empty:
            pass
        if finished.is_set():
            window.destroy()
        else:
            window.after(100, refresh)

    window.after(100, refresh)
    try:
        window.mainloop()
    finally:
        thread.join()
    return result[0] if result else 2
