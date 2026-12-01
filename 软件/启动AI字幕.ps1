$ErrorActionPreference = 'Stop'
$env:GGML_CUDA_NO_VMM = '1'
$seRoot = Join-Path $PSScriptRoot 'SubtitleEdit'
$seExe = Join-Path $seRoot 'SubtitleEdit.exe'

if (-not (Test-Path -LiteralPath $seExe -PathType Leaf)) {
    Add-Type -AssemblyName System.Windows.Forms
    [System.Windows.Forms.MessageBox]::Show("Subtitle Edit was not found at $seExe.", 'AI Batch Subtitles') | Out-Null
    exit 1
}

Start-Process -FilePath $seExe -WorkingDirectory $seRoot -Wait
