"""Entry point for packaged builds.

flet build runs main.py at the project root as the app entry point; the GUI
itself lives in app.py. Start the Flet session here so packaged apps show the
interface (importing app.main alone leaves the window blank).
"""
import flet as ft

from app import main

ft.run(main)