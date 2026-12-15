"""Hugging Face Spaces entry point (Free Gradio SDK -> serves our FastAPI dashboard on port 7860)."""

from __future__ import annotations

import os
import sys

import uvicorn

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from pdc_app.server import app as fastapi_app

if __name__ == "__main__":
    port = int(os.environ.get("PORT", os.environ.get("GRADIO_SERVER_PORT", "7860")))
    uvicorn.run(fastapi_app, host="0.0.0.0", port=port)
