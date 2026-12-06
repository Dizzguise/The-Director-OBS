[CmdletBinding()]
param(
    [string]$OBS = "$env:ProgramFiles\obs-studio",
    [string]$BuildPython = "$PSScriptRoot\..\.build-venv\Scripts\python.exe",
    [string]$SdkCache,
    [switch]$NativeOnly
)
$ErrorActionPreference = 'Stop'
$plugin = $PSScriptRoot
$project = Split-Path -Parent $plugin
$version = '33.0.3'
$buildDir = (New-Item -ItemType Directory -Force "$plugin\build\$version").FullName
$src = "$buildDir\obs-studio-$version-sources"
$qt = "$buildDir\qt"
$obsBin = "$OBS\bin\64bit"
if ((Get-Item "$obsBin\obs64.exe").VersionInfo.ProductVersion -ne $version) { throw "Expected OBS $version x64." }
function Asset($file, $url, $hash) {
    if (!(Test-Path -LiteralPath $file)) {
        $cached = if ($SdkCache) { Join-Path $SdkCache (Split-Path -Leaf $file) }
        if ($cached -and (Test-Path -LiteralPath $cached -PathType Leaf)) {
            Copy-Item -LiteralPath $cached -Destination $file
        } else {
            curl.exe -fsSL --retry 2 $url -o $file
            if ($LASTEXITCODE) { throw "Download failed: $url" }
        }
    }
    if ((Get-FileHash -LiteralPath $file).Hash -ne $hash) { throw "Incorrect SDK checksum: $file" }
}
Asset "$buildDir\source.tar.gz" "https://github.com/obsproject/obs-studio/releases/download/$version/OBS-Studio-$version-Sources.tar.gz" '784879e4ce0c5cc69a34bb6ae0ed7f0a7c5fad59950ba04c3b43614f1df41a0c'
Asset "$buildDir\qt.zip" 'https://github.com/obsproject/obs-deps/releases/download/2026-10-23/windows-deps-qt6-2026-10-23-x64.zip' '78cd7a138464bb6edcdd3b85fcd63a5a7c69e369629963f3bc395bab74fb3f47'
if (!(Test-Path "$src\libobs\obs.h")) {
    tar -m -xf "$buildDir\source.tar.gz" -C $buildDir "obs-studio-$version-sources/libobs" "obs-studio-$version-sources/frontend/api" "obs-studio-$version-sources/plugins/obs-browser/panel" "obs-studio-$version-sources/COPYING"
    if ($LASTEXITCODE) { throw 'Cannot extract OBS headers.' }
}
if (!(Test-Path "$qt\lib\Qt6Widgets.lib")) {
    New-Item -ItemType Directory -Force $qt | Out-Null
    tar -m -xf "$buildDir\qt.zip" -C $qt include lib/Qt6Widgets.lib lib/Qt6Gui.lib lib/Qt6Core.lib
    if ($LASTEXITCODE) { throw 'Cannot extract Qt SDK.' }
}
if (!$NativeOnly) {
    Asset "$buildDir\obs-deps.zip" 'https://github.com/obsproject/obs-deps/releases/download/2026-10-23/windows-deps-2026-10-23-x64.zip' '7508972a867a0ef68c26cd8bdba61fd999edd0a92fa9eb9585774de9bf51bfbe'
    Asset "$buildDir\pyav.tar.gz" 'https://files.pythonhosted.org/packages/d8/d0/879cbd987c085e3c0d45e1bb2e30445f8f5d9265603e3580c71c28687002/av-18.1.1.tar.gz' '2e364c39521e10a1599c3cffad3f1039999fe727f56bd8545746beb311a060a2'
    Asset "$buildDir\wix314-binaries.zip" 'https://github.com/wixtoolset/wix3/releases/download/wix3141rtm/wix314-binaries.zip' '6ac824e1642d6f7277d0ed7ea09411a508f6116ba6fae0aa5f2c7daa2ff43d31'
}
$vsWhere=Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
$vs = & $vsWhere -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
if (!$vs) { throw 'Install the Visual Studio x64 C++ build tools.' }
Import-Module (Join-Path $vs 'Common7\Tools\Microsoft.VisualStudio.DevShell.dll')
Enter-VsDevShell -VsInstallPath $vs -DevCmdArguments '-arch=x64 -host_arch=x64' -SkipAutomaticLocation
$toolsetRuntime = (Get-Item -LiteralPath (Join-Path $env:VCToolsRedistDir 'x64')).Parent.Name
if ($toolsetRuntime -notmatch '^14\.\d+\.\d+$') { throw "Unexpected build-tool runtime version: $toolsetRuntime" }
$vcMinimum = [version]"$toolsetRuntime.0"
if ($vcMinimum -lt [version]'14.44.0.0') { $vcMinimum = [version]'14.44.0.0' }
$python = if (!$NativeOnly) { (Resolve-Path -LiteralPath $BuildPython).Path }
$stage = [IO.Path]::GetFullPath((Join-Path $plugin 'dist\the-director'))
if (Test-Path -LiteralPath $stage) {
    $existing = Get-Item -LiteralPath $stage -Force
    $dist = Get-Item -LiteralPath (Split-Path -Parent $stage) -Force
    if ($existing.FullName -ne $stage -or
        (($existing.Attributes -bor $dist.Attributes) -band [IO.FileAttributes]::ReparsePoint)) {
        throw 'Refusing to replace a redirected build output.'
    }
    Remove-Item -LiteralPath $stage -Recurse -Force
}
New-Item -ItemType Directory -Force $stage | Out-Null
New-Item -ItemType Directory -Force "$stage\data" | Out-Null
Push-Location $buildDir
try {
    Set-Content obsconfig.h "#pragma once`n#define OBS_RELEASE_CANDIDATE 0`n#define OBS_BETA 0"
    foreach ($dll in 'obs','obs-frontend-api') {
        $exports = dumpbin /nologo /exports "$obsBin\$dll.dll" | ForEach-Object {
            if ($_ -match '^\s*\d+\s+[0-9A-F]+\s+[0-9A-F]+\s+([A-Za-z_]\w*)(?:\s|$)') { $Matches[1] }
        }
        if (!$exports) { throw "No public exports from $dll" }
        Set-Content -Encoding ascii "$dll.def" (@("LIBRARY $dll.dll",'EXPORTS') + $exports)
        lib /nologo /machine:x64 "/def:$dll.def" "/out:$dll.lib"
        if ($LASTEXITCODE) { throw 'Import library failed.' }
    }
    cl /nologo /c /std:c11 /O2 /MD /Fodirector_pcm.obj "$plugin\src\source-transport.c"
    if ($LASTEXITCODE) { throw 'Source transport failed to compile.' }
    cl /nologo /std:c++20 /utf-8 /permissive- /Zc:__cplusplus /EHsc /O2 /MD /LD /DNOMINMAX /DQT_NO_DEBUG "/I$buildDir" "/I$src\libobs" "/I$src\frontend\api" "/I$src\plugins\obs-browser\panel" "/I$qt\include" "/I$qt\include\QtWidgets" "/I$qt\include\QtCore" "/I$qt\include\QtGui" "$plugin\src\plugin.cpp" director_pcm.obj /link /Brepro "/LIBPATH:$qt\lib" Qt6Widgets.lib Qt6Gui.lib Qt6Core.lib obs.lib obs-frontend-api.lib "/OUT:$stage\the-director.dll" /IMPLIB:the-director.lib
    if ($LASTEXITCODE) { throw 'Native plugin failed to compile.' }
    Copy-Item -Force "$plugin\manifest.json" "$stage\data\manifest.json"
    Copy-Item -Force "$src\COPYING" "$stage\data\OBS-COPYING.txt"
    if (!$NativeOnly) {
        $pythonAbi = & $python -c "import sys; assert sys.maxsize > 2**32 and sys.platform == 'win32'; print(sys.implementation.cache_tag)"
        if ($LASTEXITCODE -or $pythonAbi -notmatch '^cpython-\d+$') { throw 'Use a 64-bit Windows CPython build environment.' }
        $env:DIRECTOR_PYAV = "$buildDir\pyav-obs-$pythonAbi"
        $env:DIRECTOR_OBS_BIN = $obsBin
        if (!(Test-Path "$env:DIRECTOR_PYAV\ready")) {
            $sdk = (New-Item -ItemType Directory -Force "$buildDir\media-sdk").FullName
            tar -m -xf "$buildDir\obs-deps.zip" -C $sdk include lib
            if ($LASTEXITCODE) { throw 'Failed to extract OBS media SDK.' }
            $env:INCLUDE = "$sdk\include;$env:INCLUDE"
            $env:LIB = "$sdk\lib;$env:LIB"
            $sdist = "$buildDir\av-18.1.1.tar.gz"
            Copy-Item -LiteralPath "$buildDir\pyav.tar.gz" -Destination $sdist -Force
            $wheelDir = "$buildDir\wheels-$pythonAbi"
            & $python -m pip wheel --no-cache-dir --no-deps --wheel-dir $wheelDir $sdist
            if ($LASTEXITCODE) { throw 'Could not build PyAV against the OBS media SDK.' }
            $wheel = (Get-Item "$wheelDir\av-18.1.1-*-win_amd64.whl").FullName
            & $python -m pip install --no-index --no-deps --upgrade --target $env:DIRECTOR_PYAV $wheel
            if ($LASTEXITCODE) { throw 'Could not stage the OBS-linked PyAV bindings.' }
            Set-Content "$env:DIRECTOR_PYAV\ready" 'OBS 33.0.3 x64'
        }
        cl /nologo /std:c++17 /W4 /WX /O2 /MT /EHsc /LD "$project\native\windows_microphone.cpp" /link /Brepro ksuser.lib ole32.lib "/OUT:$buildDir\windows_microphone.dll" /IMPLIB:windows_microphone.lib
        if ($LASTEXITCODE) { throw 'Windows microphone adapter failed to compile.' }
        $env:DIRECTOR_MIC_DLL = "$buildDir\windows_microphone.dll"
        & $python -m PyInstaller --noconfirm --workpath "$buildDir\engine-build" --distpath "$stage\data" "$plugin\engine\Engine.spec"
        if ($LASTEXITCODE) { throw 'Speech engine build failed.' }
        & "$plugin\packaging\stage-openssl.ps1" -Stage $stage -BuildDir $buildDir
        & $python "$plugin\packaging\audit-bundle.py" $obsBin "$vcMinimum"
        if ($LASTEXITCODE) { throw 'Distribution inventory or OBS media ABI check failed.' }
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        $output = "$plugin\dist\The-Director-Plugin-OBS-$version-Windows-x64.zip"
        $tmp = "$output.$([guid]::NewGuid()).tmp"
        [IO.Compression.ZipFile]::CreateFromDirectory($stage, $tmp, [IO.Compression.CompressionLevel]::Optimal, $true)
        Move-Item -LiteralPath $tmp -Destination $output -Force
        Get-FileHash -LiteralPath $output
        $wix = (New-Item -ItemType Directory -Force "$buildDir\wix-tools").FullName
        if (!(Test-Path "$wix\light.exe")) {
            tar -m -xf "$buildDir\wix314-binaries.zip" -C $wix
            if ($LASTEXITCODE) { throw 'Failed to extract the Windows Installer build tools.' }
        }
        & $python "$plugin\packaging\make-msi.py" $stage "$buildDir\msi" $wix "$vcMinimum"
        if ($LASTEXITCODE) { throw 'Windows Installer build failed.' }
    }
} finally { Pop-Location }
