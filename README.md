# DroidMirror

AndroidスマホのスクリーンをWindows PCへリアルタイムにストリーミング表示するソフトウェアです。

## ダウンロード（インストール不要）

ビルド済みファイルは [Releases](../../releases) ページから入手できます。

- **DroidMirror.apk** … Android端末にインストールするアプリ
- **DroidMirror.exe** … Windows PCで実行するアプリ（インストール不要、ダブルクリックで起動）

## 使い方

1. **Android側**: `DroidMirror.apk` を端末に転送してインストールします（「不明なアプリのインストールを許可」が必要な場合があります）。アプリを起動し、画面キャプチャを許可します。
2. **PC側**: `DroidMirror.exe` をダブルクリックで起動します。一度起動するとスタートメニューに登録されるので、以降は Win キーを押して「DroidMirror」と入力すれば起動できます（すでにトレイで動いている場合は、そのウィンドウが開きます）。
3. PC側のウィンドウにAndroid端末のIPアドレス（Wi-Fi設定画面で確認できます）を入力し、「接続」を押します。
4. 同じLAN（PCは有線、スマホはWiFiなど）に接続されていれば、画面がPC側に表示されます。

## 動作環境

| 項目 | 内容 |
|------|------|
| PC OS | Windows 11 |
| スマホ OS | Android 10 (API 29) 以降 |
| ネットワーク | 同一LAN |

## 開発者向け情報

ソースからビルドする場合や技術的な詳細は [CLAUDE.md](CLAUDE.md) を参照してください。

新しいリリースを作る場合は、バージョンタグ（例: `v1.0.0`）をpushすると GitHub Actions が自動的にAPKとEXEをビルドし、Releasesページに公開します。

```bash
git tag v1.0.0
git push origin v1.0.0
```
