[CmdletBinding()]
param([string]$Font = '', [string]$Python = 'python')
$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath (Join-Path $PSScriptRoot '..')
try {
    if (!(Get-Command idf.py -ErrorAction SilentlyContinue)) {
        throw 'Open an ESP-IDF 5.5.4 PowerShell environment first.'
    }
    if ($Font) {
        & $Python -X utf8 tools/generate_font.py --font $Font
        if ($LASTEXITCODE) { throw 'Font generation failed' }
        # Rebuild screen.cpp if the optional include did not exist last time.
        (Get-Item -LiteralPath 'components\ui\screen.cpp').LastWriteTime = Get-Date
    }
    idf.py build
    if ($LASTEXITCODE) { throw 'ESP-IDF build failed' }
    idf.py size
    if ($LASTEXITCODE) { throw 'Size report failed' }
} finally { Pop-Location }
