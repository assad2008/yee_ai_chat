[CmdletBinding()]
param([switch]$Ascii, [int]$Scale=3)
$ErrorActionPreference='Stop'
if ($Scale -lt 1 -or $Scale -gt 8) { throw 'Use an integer scale from 1 to 8.' }
Add-Type -AssemblyName System.Drawing
Push-Location -LiteralPath (Join-Path $PSScriptRoot '..')
try {
    $target=if ($Ascii) {'oled_ascii_test'} else {'oled_test'}
    cmake -S tests -B build-host -G Ninja
    if ($LASTEXITCODE) { throw 'CMake failed' }
    cmake --build build-host --target $target
    if ($LASTEXITCODE) { throw 'Host compilation failed' }
    $raw=Join-Path $PWD "build-host\$target.raw"
    & ".\build-host\$target.exe" $raw
    if ($LASTEXITCODE) { throw 'Rendering failed' }
    $data=[IO.File]::ReadAllBytes($raw)
    $cols=3
    $rows=[int][Math]::Ceiling($data.Length/1024/$cols)
    $image=[Drawing.Bitmap]::new((($cols*136+8)*$Scale),(($rows*72+8)*$Scale))
    $canvas=[Drawing.Graphics]::FromImage($image)
    $lit=[Drawing.SolidBrush]::new([Drawing.Color]::FromArgb(232,248,255))
    $dark=[Drawing.SolidBrush]::new([Drawing.Color]::FromArgb(4,10,15))
    try {
        $canvas.Clear([Drawing.Color]::FromArgb(32,45,55))
        for ($i=0;$i -lt $data.Length/1024;$i++) {
            $x0=(8+136*($i%$cols))*$Scale
            $y0=(8+72*[int][Math]::Floor($i/$cols))*$Scale
            $canvas.FillRectangle($dark,$x0,$y0,128*$Scale,64*$Scale)
            for ($y=0;$y -lt 64;$y++) {
                $base=$i*1024+128*($y -shr 3)
                for ($x=0;$x -lt 128;$x++) {
                    if ($data[$base+$x] -band (1 -shl ($y%8))) {
                        $canvas.FillRectangle($lit,($x0+$x*$Scale),($y0+$y*$Scale),$Scale,$Scale)
                    }
                }
            }
        }
        $file=Join-Path $PWD "build-host\$target.png"
        $image.Save($file,[Drawing.Imaging.ImageFormat]::Png)
        Write-Host $file
    } finally {
        $lit.Dispose(); $dark.Dispose(); $canvas.Dispose(); $image.Dispose()
    }
} finally { Pop-Location }
