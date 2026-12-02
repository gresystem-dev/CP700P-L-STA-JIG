# CP700P-L Standalone 양산 지그 - Windows 설치·업데이트 (README.md "설치 (Windows)")
#
#   install_windows.bat 을 두 번 클릭한다.
#
# 만드는 것: %USERPROFILE%\cp700pl_jig\app (프로그램), \venv (Python 패키지), 바탕화면 아이콘
# 다시 실행하면 프로그램만 바꾼다. 설정, 발급 대장(serials.csv), 기록(records.csv), 로그는 건드리지 않는다.
# -Root, -NoShortcut 은 시험용이다.
param(
    [string]$Root = $env:USERPROFILE,
    [switch]$NoShortcut
)
$ErrorActionPreference = "Stop"

function Stop-Install($msg) { Write-Host ""; Write-Host "설치 중단: $msg" -ForegroundColor Red; exit 1 }

$jig = Join-Path $Root "cp700pl_jig"
$app = Join-Path $jig "app"
$venv = Join-Path $jig "venv"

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
Write-Host "[1/4] Python: $(& $py[0] @pyArgs --version)"

# 2. 프로그램
New-Item -ItemType Directory -Force $app | Out-Null
foreach ($f in "jig.py", "board.py", "serials.py", "requirements.txt", "README.md") {
    Copy-Item -Force (Join-Path $PSScriptRoot $f) $app
}
Write-Host "[2/4] 프로그램: $app"

# 3. 패키지 (인터넷 필요)
$vpy = Join-Path $venv "Scripts\python.exe"
if (-not (Test-Path $vpy)) {
    & $py[0] @pyArgs -m venv $venv
    if ($LASTEXITCODE -ne 0) { Stop-Install "Python 가상 환경을 만들지 못했습니다: $venv" }
}
& $vpy -m pip install --disable-pip-version-check -q -r (Join-Path $app "requirements.txt")
if ($LASTEXITCODE -ne 0) { Stop-Install "패키지를 받지 못했습니다(인터넷 연결 확인)" }
& $vpy -c "import serial, esptool, certifi, tkinter; print('[3/4] pyserial', serial.__version__, ', esptool', esptool.__version__)"
if ($LASTEXITCODE -ne 0) { Stop-Install "패키지를 불러오지 못했습니다" }

# 4. 바탕화면 아이콘
if (-not $NoShortcut) {
    $lnk = Join-Path ([Environment]::GetFolderPath("Desktop")) "CP700P-L 양산 지그.lnk"
    $s = (New-Object -ComObject WScript.Shell).CreateShortcut($lnk)
    $s.TargetPath = Join-Path $venv "Scripts\pythonw.exe"
    $s.Arguments = '"' + (Join-Path $app "jig.py") + '"'
    $s.WorkingDirectory = $app
    $s.Save()
    Write-Host "[4/4] 바탕화면 아이콘: $lnk"
}

# 확인: 보드 케이블(CH9102), 시간대
$ports = @(Get-CimInstance Win32_PnPEntity -Filter "PNPDeviceID LIKE 'USB%VID_1A86%'" | Where-Object { $_.Name -match 'COM\d+' })
if ($ports.Count) { $ports | ForEach-Object { Write-Host "보드 케이블: $($_.Name)" } }
else { Write-Host "보드 케이블(CH9102)이 보이지 않습니다. 연결해도 지그 화면에 포트가 없으면 README 의 드라이버 항목을 보세요." -ForegroundColor Yellow }
$tz = (Get-TimeZone).Id
if ($tz -ne "Korea Standard Time") { Write-Host "시간대가 $tz 입니다. 기록 시각이 PC 시각이므로 서울로 바꾸세요." -ForegroundColor Yellow }
Write-Host "설치가 끝났습니다." -ForegroundColor Green
