$ErrorActionPreference = 'Stop'
$plugin = (Resolve-Path "$PSScriptRoot\..").Path
$buildDir = "$plugin\build\33.0.3"
$src = "$buildDir\obs-studio-33.0.3-sources"
$qt = "$buildDir\qt"
$vsWhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
$vs = & $vsWhere -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
Import-Module (Join-Path $vs 'Common7\Tools\Microsoft.VisualStudio.DevShell.dll')
Enter-VsDevShell -VsInstallPath $vs -DevCmdArguments '-arch=x64 -host_arch=x64' -SkipAutomaticLocation
Push-Location $buildDir
try {
    cl /nologo /std:c++17 /EHsc /O2 /MT /LD "$PSScriptRoot\synthetic-endpoint.cpp" /link /OUT:synthetic-endpoint.dll
    if ($LASTEXITCODE) { throw 'Could not build synthetic endpoint.' }
    cl /nologo /std:c11 /W4 /O2 /MD /LD "$plugin\src\source-transport.c" /link /OUT:director-pcm-test.dll
    if ($LASTEXITCODE) { throw 'Could not build the PCM transport fixture.' }
    cl /nologo /std:c11 /O2 /MD /LD "/I$buildDir" "/I$src\libobs" "$PSScriptRoot\empty-core.c" /link obs.lib /OUT:empty-core.dll
    if ($LASTEXITCODE) { throw 'Could not build empty core fixture.' }
    cl /nologo /std:c++20 /utf-8 /permissive- /Zc:__cplusplus /EHsc /O2 /MD /LD /DNOMINMAX /DQT_NO_DEBUG "/I$buildDir" "/I$src\libobs" "/I$src\frontend\api" "/I$src\plugins\obs-browser\panel" "/I$qt\include" "/I$qt\include\QtWidgets" "/I$qt\include\QtCore" "/I$qt\include\QtGui" "$PSScriptRoot\rehearsal.cpp" /link "/LIBPATH:$qt\lib" Qt6Widgets.lib Qt6Gui.lib Qt6Core.lib obs.lib obs-frontend-api.lib /OUT:rehearsal-driver.dll
    if ($LASTEXITCODE) { throw 'Could not build rehearsal driver.' }
} finally { Pop-Location }
