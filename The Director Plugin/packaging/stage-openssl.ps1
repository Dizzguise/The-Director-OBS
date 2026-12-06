[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string] $Stage,
    [Parameter(Mandatory)] [string] $BuildDir
)

$ErrorActionPreference = 'Stop'
# CPython's Windows dependency for the 3.14 OpenSSL security backport (GH-162951).
$commit = 'ef8a8d56d8eb5285bef39a1c6c9887f48b9b9d58'
$source = "https://raw.githubusercontent.com/python/cpython-bin-deps/$commit/amd64"
$assets = [ordered] @{
    'libcrypto-3.dll' = '2E9C9FC7863E9EEB8BC5A75B6E149425FE89E55BD6215928DAEEDBA495BAA01A'
    'libssl-3.dll'    = 'BB341D208EFC9BD568EE39200C7FE590057A4FFC08F1553978E11CD740E0CAA9'
    'LICENSE.txt'     = 'ED72CE2B51EE58F117E5A021E2E04AF158857F40269FBC03491F0B2A99DBCC96'
}
$engine = Join-Path $Stage 'data/engine/_internal'
$notices = Join-Path $Stage 'data/notices'
$cache = Join-Path $BuildDir 'openssl-3.5.10-amd64'
if (!(Test-Path -LiteralPath $engine -PathType Container)) {
    throw 'Freeze the Windows speech engine before staging patched OpenSSL.'
}
foreach ($name in @('libcrypto-3.dll', 'libssl-3.dll')) {
    if (!(Test-Path -LiteralPath (Join-Path $engine $name) -PathType Leaf)) {
        throw "The frozen engine is missing its expected OpenSSL dependency: $name"
    }
}

New-Item -ItemType Directory -Path $cache, $notices -Force | Out-Null
foreach ($name in $assets.Keys) {
    $destination = Join-Path $cache $name
    if (!(Test-Path -LiteralPath $destination -PathType Leaf)) {
        $pending = "$destination.$([guid]::NewGuid()).partial"
        try {
            & curl.exe -fsSL --retry 2 "$source/$name" -o $pending
            if ($LASTEXITCODE -ne 0 -or (Get-FileHash -LiteralPath $pending).Hash -ne $assets[$name]) {
                throw "Download or integrity check failed for $name."
            }
            Move-Item -LiteralPath $pending -Destination $destination
        } finally {
            if (Test-Path -LiteralPath $pending) {
                Remove-Item -LiteralPath $pending
            }
        }
    }
    if ((Get-FileHash -LiteralPath $destination).Hash -ne $assets[$name]) {
        throw "Integrity check failed for cached OpenSSL file: $name"
    }
}
foreach ($name in @('libcrypto-3.dll', 'libssl-3.dll')) {
    Copy-Item -LiteralPath (Join-Path $cache $name) -Destination (Join-Path $engine $name) -Force
}
Copy-Item -LiteralPath (Join-Path $cache 'LICENSE.txt') -Destination (Join-Path $notices 'OpenSSL-LICENSE.txt') -Force
@"
OpenSSL 3.5.10, Windows amd64, Apache License 2.0.
Official CPython dependency snapshot: https://github.com/python/cpython-bin-deps/tree/$commit/amd64
CPython 3.14 security backport: https://github.com/python/cpython/pull/162951
Upstream OpenSSL source: https://github.com/openssl/openssl/releases/tag/openssl-3.5.10
"@ | Set-Content -LiteralPath (Join-Path $notices 'OpenSSL-SOURCE.txt') -Encoding ascii
Write-Host 'Staged the pinned OpenSSL 3.5.10 amd64 libraries and notices.'
