<#
.SYNOPSIS
    DroidMirror のリリース用署名鍵を作り、GitHub の Secrets に登録します（最初に1回だけ）。

.DESCRIPTION
    Android は「前の版と同じ鍵で署名された APK」でないと上書き更新を許しません。
    GitHub Actions はこのスクリプトが登録した鍵で毎回 APK に署名するので、
    リリースをまたいで上書き更新できるようになります。

    すでに鍵ファイルがある場合は作り直さず、その鍵を Secrets に登録し直すだけです。

    実行例（リポジトリのフォルダで）:
        powershell -ExecutionPolicy Bypass -File scripts\setup-signing.ps1

.PARAMETER KeystorePath
    鍵ファイルの保存先（既定: リポジトリの signing\DroidMirror-release.jks）。
    signing\ の中身は .gitignore で除外されているので、コミットされません。

.PARAMETER Alias
    鍵の別名。
#>
param(
    [string]$KeystorePath = (Join-Path $PSScriptRoot '..\signing\DroidMirror-release.jks'),
    [string]$Alias = 'droidmirror'
)

# Native tools (keytool, gh) report progress on stderr, which some hosts turn
# into PowerShell errors; so failures are checked by exit code instead of
# making every error fatal.
$ErrorActionPreference = 'Continue'

function Find-Keytool {
    $cmd = Get-Command keytool -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $candidates = @()
    if ($env:JAVA_HOME) { $candidates += Join-Path $env:JAVA_HOME 'bin\keytool.exe' }
    $candidates += 'C:\Program Files\Android\Android Studio\jbr\bin\keytool.exe'
    $candidates += Get-ChildItem 'C:\Program Files\Eclipse Adoptium\*\bin\keytool.exe' -ErrorAction SilentlyContinue |
        ForEach-Object { $_.FullName }
    foreach ($c in $candidates) {
        if ($c -and (Test-Path $c)) { return $c }
    }
    return $null
}

# Runs a native command with its output discarded and returns its exit code.
function Invoke-Quietly([scriptblock]$command) {
    & $command *> $null
    return $LASTEXITCODE
}

# The password reaches gh as a command-line argument; keep it to characters
# that Windows PowerShell passes through unchanged.
function Test-PasswordChars([string]$password) {
    return $password -match '^[\x21-\x7E]+$' -and -not $password.Contains('"')
}

function Read-PlainPassword([string]$prompt) {
    $secure = Read-Host -Prompt $prompt -AsSecureString
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try {
        return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
    } finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
}

# --- 必要なツールの確認 ---
$keytool = Find-Keytool
if (-not $keytool) {
    Write-Host 'keytool が見つかりません。Android Studio か JDK をインストールしてください。' -ForegroundColor Red
    exit 1
}
if (-not (Get-Command gh -ErrorAction SilentlyContinue)) {
    Write-Host 'GitHub CLI (gh) が見つかりません。https://cli.github.com/ からインストールしてください。' -ForegroundColor Red
    exit 1
}
if ((Invoke-Quietly { gh auth status }) -ne 0) {
    Write-Host 'GitHub CLI にログインしていません。先に「gh auth login」を実行してください。' -ForegroundColor Red
    exit 1
}
$repo = gh repo view --json nameWithOwner -q .nameWithOwner
if ($LASTEXITCODE -ne 0 -or -not $repo) {
    Write-Host 'GitHub のリポジトリを特定できません。DroidMirror のフォルダで実行してください。' -ForegroundColor Red
    exit 1
}
Write-Host "登録先リポジトリ: $repo"

# --- 鍵の作成（または既存の鍵の確認） ---
$KeystorePath = [IO.Path]::GetFullPath($KeystorePath)
$existing = Test-Path $KeystorePath
if ($existing) {
    Write-Host "既存の鍵ファイルを使います: $KeystorePath"
    $password = Read-PlainPassword '鍵ファイルのパスワード'
    if (-not (Test-PasswordChars $password)) {
        Write-Host 'このスクリプトは、半角英数字と記号（空白と " を除く）のパスワードにだけ対応しています。' -ForegroundColor Red
        exit 1
    }
} else {
    Write-Host "新しい鍵ファイルを作ります: $KeystorePath"
    New-Item -ItemType Directory -Force (Split-Path $KeystorePath) | Out-Null
    Write-Host 'パスワードは半角英数字と記号で6文字以上にしてください（空白と " は使えません）。'
    while ($true) {
        $password = Read-PlainPassword 'パスワード'
        $again = Read-PlainPassword 'パスワード（確認）'
        if ($password -cne $again) {
            Write-Host 'パスワードが一致しません。もう一度入力してください。' -ForegroundColor Yellow
        } elseif ($password.Length -lt 6) {
            Write-Host 'パスワードは6文字以上にしてください。' -ForegroundColor Yellow
        } elseif (-not (Test-PasswordChars $password)) {
            Write-Host '使えない文字が含まれています（全角文字・空白・" は使えません）。' -ForegroundColor Yellow
        } else {
            break
        }
    }
}

# keytool には環境変数経由で渡す（コマンドラインに出さない）。
$env:DROIDMIRROR_SETUP_PASS = $password
try {
    if ($existing) {
        $listed = Invoke-Quietly {
            & $keytool -list -keystore $KeystorePath -alias $Alias -storepass:env DROIDMIRROR_SETUP_PASS
        }
        if ($listed -ne 0) {
            Write-Host "パスワードが違うか、別名「$Alias」の鍵がありません。" -ForegroundColor Red
            exit 1
        }
    } else {
        & $keytool -genkeypair -storetype PKCS12 -keystore $KeystorePath -alias $Alias `
            -keyalg RSA -keysize 4096 -validity 10000 -dname 'CN=DroidMirror' `
            -storepass:env DROIDMIRROR_SETUP_PASS -keypass:env DROIDMIRROR_SETUP_PASS
        if ($LASTEXITCODE -ne 0) {
            Write-Host '鍵の作成に失敗しました。' -ForegroundColor Red
            exit 1
        }
    }
} finally {
    Remove-Item Env:\DROIDMIRROR_SETUP_PASS -ErrorAction SilentlyContinue
}

# --- GitHub Secrets に登録 ---
try {
    $keystoreBase64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes($KeystorePath))
} catch {
    Write-Host "鍵ファイルを読み込めません: $KeystorePath" -ForegroundColor Red
    exit 1
}
$secrets = [ordered]@{
    ANDROID_KEYSTORE_BASE64   = $keystoreBase64
    ANDROID_KEYSTORE_PASSWORD = $password
    ANDROID_KEY_ALIAS         = $Alias
}
foreach ($name in $secrets.Keys) {
    gh secret set $name --repo $repo "--body=$($secrets[$name])"
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Secret「$name」の登録に失敗しました。" -ForegroundColor Red
        exit 1
    }
}

Write-Host ''
Write-Host '完了しました。次のリリースから APK はこの鍵で署名されます。' -ForegroundColor Green
Write-Host ''
Write-Host '【重要】鍵ファイルとパスワードは必ずバックアップしてください。' -ForegroundColor Yellow
Write-Host "  鍵ファイル: $KeystorePath"
Write-Host '  なくすと、スマホアプリを上書き更新できなくなります（全員が入れ直しになります）。'
Write-Host '  USBメモリやクラウドなど、PCとは別の場所にも保存しておくのがおすすめです。'
