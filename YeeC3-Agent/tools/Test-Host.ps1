[CmdletBinding()]
param([string]$AgentServer = '', [string]$Python = 'python')
$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath (Join-Path $PSScriptRoot '..')
try {
    cmake -S tests -B build-host -G Ninja
    if ($LASTEXITCODE) { throw 'CMake configure failed' }
    cmake --build build-host
    if ($LASTEXITCODE) { throw 'C++ build failed' }
    ctest --test-dir build-host --output-on-failure
    if ($LASTEXITCODE) { throw 'Host tests failed' }
    if (Get-Command node -ErrorAction SilentlyContinue) {
        node tests/web_test.js
        if ($LASTEXITCODE) { throw 'Web test failed' }
    } else {
        Write-Warning 'Node.js unavailable, skipped the management page test.'
    }
    if ($AgentServer) {
        if (!(Test-Path -LiteralPath (Join-Path $AgentServer 'app\core\protocol.py'))) {
            throw 'Specify the agent_server directory.'
        }
        $oldPreference = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        & $Python -B -X utf8 tests/test_agent_server.py --server $AgentServer --bridge build-host/mock_bridge.exe 2>&1 |
            ForEach-Object { Write-Host $_ }
        $code = $LASTEXITCODE
        $ErrorActionPreference = $oldPreference
        if ($code) { throw 'AgentServer mock integration failed' }
    }
} finally { Pop-Location }
