# DroidMirror

AndroidスマホのスクリーンをWindows PCへリアルタイムにストリーミング表示するソフトウェア。

## プロジェクト概要

- **目的**: Android端末の画面をWiFi経由でWindows PCにリアルタイム転送・表示する
- **用途**: 個人の趣味プロジェクト
- **プロジェクト名**: DroidMirror

## 動作環境

| 項目 | 内容 |
|------|------|
| PC OS | Windows 11 Home |
| スマホ OS | Android |
| ネットワーク | 同一LAN（PCはLAN有線、スマホはWiFi） |

### ネットワーク構成

```
ONU ─(LAN)─ PC (Windows 11)
 └─(LAN)─ Router ─(WiFi)─ Android スマホ
```

## 技術スタック

### Android側（送信）

| 技術 | 用途 |
|------|------|
| Kotlin | 実装言語 |
| MediaProjection API | OS公式の画面キャプチャAPI |
| MediaCodec (H.264) | ハードウェアエンコード（低遅延） |
| TCP ソケット | H.264ストリームの送信 |

### PC側（受信）

| 技術 | 用途 |
|------|------|
| Python 3 | 実装言語 |
| PyAV (FFmpeg) | H.264デコード（低遅延モード） |
| OpenCV (opencv-python) | フレーム表示 |
| TCP ソケット | H.264ストリームの受信 |

## システム構成

```
┌──────────────────────────────────┐
│  Android (Kotlin)                │
│  MediaProjection → ImageReader   │
│  → MediaCodec H.264 encode       │
│  → TCP Server (ポート: 5000)     │
└─────────────┬────────────────────┘
              │ WiFi → LAN
              ▼
┌──────────────────────────────────┐
│  Windows PC (Python)             │
│  TCP Client → PyAV (FFmpeg)     │
│  → numpy frame → OpenCV 表示    │
└──────────────────────────────────┘
```

## 想定遅延

| 処理 | 遅延 |
|------|------|
| 画面キャプチャ | ~16ms (60fps) |
| H.264 ハードウェアエンコード | ~10ms |
| WiFi → LAN 転送 | ~15〜30ms |
| FFmpeg デコード + 表示 | ~10ms |
| **合計** | **約50〜70ms** |

## ディレクトリ構成（予定）

```
DroidMirror/
├── AGENTS.md
├── android/          # Kotlinプロジェクト (Android Studio)
│   └── app/
│       └── src/main/java/com/droidmirror/
│           ├── MainActivity.kt
│           ├── ScreenCaptureService.kt
│           └── StreamSender.kt
└── pc/               # Pythonプロジェクト
    ├── requirements.txt
    └── receiver.py
```

## 開発方針

- 実装はAIが行う
- 遅延最小化を最優先とする
- H.264ハードウェアエンコード（MediaCodec）を使用し、低遅延モードで動作させる
- FFmpegの低遅延フラグ（`-flags low_delay -fflags nobuffer`）を使用する
