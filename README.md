# FFmpeg Clip Trimmer (Portable Win11 App)

Simple desktop app that keeps an inclusive timecode segment and discards everything outside it.

## User Features

- Select clip from file picker
- Drag and drop clip into the app window
- Enter start and end as `HH MM SS FF`
- Optional FPS auto-detect via `ffprobe`
- `Overwrite (Save)` replaces the original clip
- `Save As` writes a new clip
- Uses ffmpeg stream copy (`-c copy`) to preserve original codec/container

## Portable Deployment Goal

The distributed app runs on a new Windows 11 machine without installing Python/.NET and without admin rights.

How this is achieved:

- Build produces a standalone executable package
- `ffmpeg.exe` and `ffprobe.exe` are bundled into the app
- End users only extract and run the app folder (or zip)

## Build Portable Package (Developer Machine)

1. Put binaries in `ffmpeg/`:
  - `ffmpeg/ffmpeg.exe`
  - `ffmpeg/ffprobe.exe`
2. Run:

```powershell
.\build_portable.ps1
```

3. Deliver either:
  - `portable/ClipTrimmer/` folder
  - `portable/ClipTrimmer-portable.zip`

## Runtime Notes

- End timecode is inclusive. Internally, one frame duration is added so ffmpeg receives an exclusive endpoint.
- This build uses stream copy (`-c copy`), so boundary precision is keyframe-dependent.
- GUI preview/timeline can be added next after this working portable baseline.
