@echo off
cd /d "%~dp0"
python -c "import cv2, numpy, PIL, customtkinter" 2>nul || pip install -r requirements.txt
start "" pythonw macro_image.py
