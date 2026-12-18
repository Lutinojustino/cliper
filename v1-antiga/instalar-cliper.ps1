# Instalador do Cliper (Windows 10/11). Instala Python, ffmpeg, yt-dlp e cria o Cliper.exe.
$ErrorActionPreference = 'Continue'
$src  = $PSScriptRoot
$dest = Join-Path $env:USERPROFILE 'Cliper'

function Say($m)  { Write-Host "`n==> $m" -ForegroundColor Cyan }
function Fail($m) { Write-Host "`nERRO: $m" -ForegroundColor Red; exit 1 }
function Refresh-Path { $env:Path = [Environment]::GetEnvironmentVariable('Path','Machine') + ';' + [Environment]::GetEnvironmentVariable('Path','User') }
function Winget($id) {
  if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
    Fail "O winget nao foi encontrado. Instale o 'Instalador de Aplicativo' na Microsoft Store e rode de novo (ou instale $id manualmente)."
  }
  winget install --id $id -e --silent --accept-package-agreements --accept-source-agreements
  Refresh-Path
}
function Find-Python {
  if (Get-Command py -ErrorAction SilentlyContinue) {
    foreach ($v in '3.12','3.11','3.13','3.10') {
      $p = & py "-$v" -c "import sys;print(sys.executable)" 2>$null
      if ($LASTEXITCODE -eq 0 -and $p) { return $p }
    }
  }
  $c = Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe" -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($c) { return $c.FullName }
  return $null
}
function Find-Ffmpeg {
  $c = Get-Command ffmpeg.exe -ErrorAction SilentlyContinue
  if ($c) { return $c.Source }
  $f = Get-ChildItem "$env:LOCALAPPDATA\Microsoft\WinGet\Packages" -Recurse -Filter ffmpeg.exe -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($f) { return $f.FullName }
  return $null
}
function Link($path, $target, $arguments) {
  $w = New-Object -ComObject WScript.Shell
  $s = $w.CreateShortcut($path)
  $s.TargetPath = $target
  if ($arguments) { $s.Arguments = $arguments }
  $s.WorkingDirectory = $dest
  $s.Save()
}

Write-Host "Instalador do Cliper" -ForegroundColor Green
if (-not (Test-Path "$src\app\app.py")) { Fail "Pasta 'app' nao encontrada ao lado do instalador. Extraia o ZIP inteiro antes de instalar." }

Say "Fechando o Cliper, se estiver aberto"
Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.Path -and $_.Path -like "$dest\*" } | Stop-Process -Force -ErrorAction SilentlyContinue

Say "Verificando o Python"
$py = Find-Python
if (-not $py) { Winget 'Python.Python.3.12'; $py = Find-Python }
if (-not $py) { Fail "Nao consegui instalar o Python. Instale o Python 3.12 em python.org (marque 'Add to PATH') e rode de novo." }
Write-Host "Python: $py"

Say "Verificando o ffmpeg"
$ff = Find-Ffmpeg
if (-not $ff) { Winget 'Gyan.FFmpeg'; $ff = Find-Ffmpeg }
if (-not $ff) { Fail "Nao consegui instalar o ffmpeg. Instale manualmente (ffmpeg.org) e rode de novo." }
Write-Host "ffmpeg: $ff"

Say "Copiando o programa para $dest"
New-Item -ItemType Directory -Force "$dest\app","$dest\dados","$dest\cortes","$dest\build" | Out-Null
Copy-Item "$src\app\*" "$dest\app" -Recurse -Force
Copy-Item "$src\launcher.py" "$dest\build\launcher.py" -Force
@{ ffmpeg = $ff } | ConvertTo-Json | Set-Content "$dest\dados\config.json" -Encoding UTF8

Say "Criando o ambiente Python e instalando dependencias (pode demorar)"
if (-not (Test-Path "$dest\venv\Scripts\python.exe")) { & $py -m venv "$dest\venv" }
$vpy = "$dest\venv\Scripts\python.exe"
& $vpy -m pip install --upgrade pip
& $vpy -m pip install --upgrade "yt-dlp[default,curl-cffi]" numpy pyinstaller
if ($LASTEXITCODE -ne 0) { & $vpy -m pip install --upgrade yt-dlp numpy pyinstaller }
if ($LASTEXITCODE -ne 0) { Fail "Falha ao instalar as dependencias. Verifique a internet e rode de novo." }

Say "Instalando a transcricao (necessaria para as legendas)"
& $vpy -m pip install --upgrade faster-whisper
if ($LASTEXITCODE -ne 0) { Write-Host "ATENCAO: a transcricao nao foi instalada, entao os cortes ficarao SEM legenda. Verifique a internet e rode o instalador de novo." -ForegroundColor Red }

Say "Instalando a deteccao automatica da webcam (OpenCV)"
& $vpy -m pip install --upgrade "opencv-python-headless<5"
if ($LASTEXITCODE -ne 0) { Write-Host "ATENCAO: OpenCV nao instalado. Escolha webcam 'Manual' na tela ou rode o instalador de novo." -ForegroundColor Yellow }

Say "Gerando o Cliper.exe"
& $vpy -m PyInstaller --noconfirm --onefile --noconsole --name Cliper --distpath $dest --workpath "$dest\build\w" --specpath "$dest\build" "$dest\build\launcher.py"
if (Test-Path "$dest\Cliper.exe") { $alvo = "$dest\Cliper.exe"; $arg = $null }
else {
  Write-Host "Nao foi possivel gerar o .exe; usando atalho direto." -ForegroundColor Yellow
  $alvo = "$dest\venv\Scripts\pythonw.exe"; $arg = "`"$dest\app\app.py`""
}

Say "Criando atalhos"
Link ([Environment]::GetFolderPath('Desktop') + '\Cliper.lnk') $alvo $arg
Link "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\Cliper.lnk" $alvo $arg
$r = Read-Host "Abrir o Cliper junto com o Windows? (s/N)"
$startup = "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\Startup\Cliper.lnk"
if ($r -match '^[sSyY]') {
  $a2 = if ($arg) { "$arg --silencioso" } else { "--silencioso" }
  Link $startup $alvo $a2
} else { Remove-Item $startup -ErrorAction SilentlyContinue }

Write-Host "`nCliper instalado! Abra pelo atalho na area de trabalho." -ForegroundColor Green
$r = Read-Host "Abrir agora? (S/n)"
if ($r -notmatch '^[nN]') { if ($arg) { Start-Process $alvo -ArgumentList $arg } else { Start-Process $alvo } }
