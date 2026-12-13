[CmdletBinding(SupportsShouldProcess)]
param([string]$DestinationParent = 'E:\MyProjects\YeeXiaozhi')
$ErrorActionPreference = 'Stop'
$src = (Get-Item -LiteralPath (Join-Path $PSScriptRoot '..')).FullName
$parent = Get-Item -LiteralPath $DestinationParent
if (!$parent.PSIsContainer -or $parent.PSProvider.Name -ne 'FileSystem') { throw 'Select a local parent directory.' }
$dest = Join-Path $parent.FullName 'YeeC3-Agent'
if (Test-Path -LiteralPath $dest) { throw "Will not overwrite $dest" }
if ($dest.StartsWith($src + '\', [StringComparison]::OrdinalIgnoreCase)) { throw 'Destination inside source.' }
$files = @('.gitignore','README.md','CMakeLists.txt','sdkconfig.defaults')
foreach ($dir in @('boards','components','main','profiles','tests','tools','web')) {
    foreach ($file in Get-ChildItem -LiteralPath (Join-Path $src $dir) -Recurse -File) {
        $name = $file.FullName.Substring($src.Length+1)
        if ($name -match '(^|[\\/])(generated|__pycache__|build[^\\/]*|managed_components)[\\/]') { continue }
        if ($file.Name -in @('CMakeLists.txt','idf_component.yml') -or
            $file.Extension -in @('.cpp','.c','.hpp','.h','.csv','.py','.ps1','.html','.js','.md')) {
            $files += $name
        }
    }
}
if ($PSCmdlet.ShouldProcess($dest, 'Create source tree')) {
    New-Item -ItemType Directory -Path $dest -ErrorAction Stop | Out-Null
    foreach ($name in $files) {
        $to = Join-Path $dest $name
        [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($to)) | Out-Null
        $source = Join-Path $src $name
        [IO.File]::Copy($source,$to,$false)
        if ((Get-FileHash -LiteralPath $source).Hash -ne (Get-FileHash -LiteralPath $to).Hash) {
            throw "Verification failed for $name"
        }
    }
    Write-Host "Installed and verified $($files.Count) source files in $dest"
}
