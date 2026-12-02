# CP700P-L Standalone 양산 지그 - Windows 설치·업데이트 (README.md "설치 (Windows)")
#
#   install_windows.bat                                          두 번 클릭. 제품 번호 범위를 묻는다
#   install_windows.bat -SerialStart <시작> -SerialEnd <끝>
#
# 만드는 것: %USERPROFILE%\cp700pl_jig\app (프로그램), \venv (Python 패키지), 바탕화면 아이콘,
#            %USERPROFILE%\.config\cp700pl_jig\settings.json (없을 때만)
# 다시 실행하면 프로그램만 바꾼다. 설정, 발급 대장(serials.csv), 기록(records.csv), 로그는 건드리지 않는다.
# -Root, -NoShortcut 은 시험용이다.
param(
    [string]$SerialStart = "",
    [string]$SerialEnd = "",
    [string]$Root = $env:USERPROFILE,
    [switch]$NoShortcut
)
$ErrorActionPreference = "Stop"

function Stop-Install($msg) { Write-Host ""; Write-Host "설치 중단: $msg" -ForegroundColor Red; exit 1 }
function Test-Product($s) { return ($s -match '^\d{6}$') -and ([int]$s -ge 600101) -and ([int]$s -le 699999) }

$jig = Join-Path $Root "cp700pl_jig"
$app = Join-Path $jig "app"
$venv = Join-Path $jig "venv"
$confDir = Join-Path $Root ".config\cp700pl_jig"
$conf = Join-Path $confDir "settings.json"

# 1. Python 3.9 이상 (python.org 설치본, tkinter 포함)
$py = $null
$check = "import sys,tkinter; sys.exit(0 if sys.version_info>=(3,9) else 1)"
foreach ($c in @(@("py", "-3"), @("python"))) {
    if (-not (Get-Command $c[0] -ErrorAction SilentlyContinue)) { continue }
    $rest = @($c | Select-Object -Skip 1)
    $ErrorActionPreference = "Continue"      # 스토어용 가짜 python.exe 는 stderr 로 안내만 낸다
    & $c[0] @rest -c $check 2>$null
    $ok = ($LASTEXITCODE -eq 0)
    $ErrorActionPreference = "Stop"
    if ($ok) { $py = $c; break }
}
if (-not $py) {
    Stop-Install ("Python 3.9 이상이 없습니다. 아래 명령으로 설치하고 이 창을 닫은 뒤 다시 실행하세요.`n" +
                  "  winget install -e --id Python.Python.3.12`n" +
                  "또는 https://www.python.org/downloads/windows/ 의 64-bit 설치본")
}
$pyArgs = @($py | Select-Object -Skip 1)
Write-Host "[1/5] Python: $(& $py[0] @pyArgs --version)"

# 2. 제품 번호 범위: 다른 지그 PC 와 겹치면 같은 번호가 두 대에 나간다
if (Test-Path $conf) {
    Write-Host "[2/5] 설정 유지: $conf"
    if ($SerialStart -or $SerialEnd) { Write-Host "      번호 범위는 지그 화면에서 바꾸세요(설정 파일이 이미 있음)." -ForegroundColor Yellow }
} else {
    Write-Host "[2/5] 이 PC 가 발급할 제품 번호 범위 (600101~699999)"
    Write-Host "      다른 지그 PC 의 범위와 겹치면 안 됩니다. 배정받은 번호를 넣으세요." -ForegroundColor Yellow
    if (-not $SerialStart) { $SerialStart = Read-Host "      시작 번호" }
    if (-not $SerialEnd) { $SerialEnd = Read-Host "      끝 번호" }
    if (-not (Test-Product $SerialStart) -or -not (Test-Product $SerialEnd) -or ([int]$SerialStart -gt [int]$SerialEnd)) {
        Stop-Install "번호 범위가 잘못됐습니다: '$SerialStart' ~ '$SerialEnd'"
    }
}

# 3. 프로그램
New-Item -ItemType Directory -Force $app | Out-Null
foreach ($f in "jig.py", "board.py", "serials.py", "requirements.txt", "README.md") {
    Copy-Item -Force (Join-Path $PSScriptRoot $f) $app
}
Write-Host "[3/5] 프로그램: $app"

# 4. 패키지 (인터넷 필요)
$vpy = Join-Path $venv "Scripts\python.exe"
if (-not (Test-Path $vpy)) {
    & $py[0] @pyArgs -m venv $venv
    if ($LASTEXITCODE -ne 0) { Stop-Install "Python 가상 환경을 만들지 못했습니다: $venv" }
}
& $vpy -m pip install --disable-pip-version-check -q -r (Join-Path $app "requirements.txt")
if ($LASTEXITCODE -ne 0) { Stop-Install "패키지를 받지 못했습니다(인터넷 연결 확인)" }
& $vpy -c "import serial, esptool, certifi, tkinter; print('[4/5] pyserial', serial.__version__, ', esptool', esptool.__version__)"
if ($LASTEXITCODE -ne 0) { Stop-Install "패키지를 불러오지 못했습니다" }

# 설정은 여기까지 성공한 뒤에 쓴다(중간에 멈추면 다음 실행에서 번호를 다시 묻는다)
if (-not (Test-Path $conf)) {
    New-Item -ItemType Directory -Force $confDir | Out-Null
    $json = @{ sn_mode = "product"; sn_start = $SerialStart; sn_end = $SerialEnd } | ConvertTo-Json
    [IO.File]::WriteAllText($conf, $json)    # BOM 없는 UTF-8
}

# 5. 바탕화면 아이콘
if (-not $NoShortcut) {
    $lnk = Join-Path ([Environment]::GetFolderPath("Desktop")) "CP700P-L 양산 지그.lnk"
    $s = (New-Object -ComObject WScript.Shell).CreateShortcut($lnk)
    $s.TargetPath = Join-Path $venv "Scripts\pythonw.exe"
    $s.Arguments = '"' + (Join-Path $app "jig.py") + '"'
    $s.WorkingDirectory = $app
    $s.Save()
    Write-Host "[5/5] 바탕화면 아이콘: $lnk"
}

# 확인: 보드 케이블(CH9102), 시간대
$ports = @(Get-CimInstance Win32_PnPEntity -Filter "PNPDeviceID LIKE 'USB%VID_1A86%'" | Where-Object { $_.Name -match 'COM\d+' })
if ($ports.Count) { $ports | ForEach-Object { Write-Host "보드 케이블: $($_.Name)" } }
else { Write-Host "보드 케이블(CH9102)이 보이지 않습니다. 연결해도 지그 화면에 포트가 없으면 README 의 드라이버 항목을 보세요." -ForegroundColor Yellow }
$tz = (Get-TimeZone).Id
if ($tz -ne "Korea Standard Time") { Write-Host "시간대가 $tz 입니다. 기록 시각이 PC 시각이므로 서울로 바꾸세요." -ForegroundColor Yellow }
Write-Host "설치가 끝났습니다." -ForegroundColor Green
