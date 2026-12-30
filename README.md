# Macro Image

Image-based auto clicker for Windows, by **THXPLAY**.

Every loop it takes a screenshot, finds your target images (multi-scale template matching with adjustable accuracy) and clicks them, step by step. A **Motherflow** chains several flows and switches between them when a trigger image appears.

## Download

Get `MacroImage.exe` from the [latest release](https://github.com/thxplay/MacroImage/releases/latest). Put it in its own folder and run it; your flows and images are stored next to the exe.

## Updates

The app checks the latest GitHub release when it starts (Settings → Updates) and offers to install a newer version. Your flows and images are kept.

## Run from source

```
pip install -r requirements.txt
python macro_image.py
```
