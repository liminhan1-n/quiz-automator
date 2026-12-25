param(
    [string]$ImagePath,
    [switch]$ListLanguages,
    [switch]$WithLayout
)

$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.Runtime.WindowsRuntime

$storageFileType = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
$bitmapDecoderType = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
$softwareBitmapType = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
$ocrEngineType = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$ocrResultType = [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType = WindowsRuntime]
$randomAccessStreamType = [Windows.Storage.Streams.IRandomAccessStream, Windows.Storage, ContentType = WindowsRuntime]

function Wait-WinRtOperation {
    param($Operation, [Type]$ResultType, [string]$Stage)

    $asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() |
        Where-Object {
            $_.Name -eq "AsTask" -and
            $_.IsGenericMethod -and
            $_.GetParameters().Count -eq 1 -and
            $_.GetParameters()[0].ParameterType.Name.StartsWith("IAsyncOperation") -and
            $_.GetParameters()[0].ParameterType.GetGenericArguments().Count -eq 1
        } |
        Select-Object -First 1
    if (-not $asTask) {
        throw "Windows Runtime async bridge is unavailable."
    }

    $genericTask = $asTask.MakeGenericMethod($ResultType)
    $task = $genericTask.Invoke($null, @($Operation))
    try {
        $task.Wait()
    }
    catch {
        if ($task.Exception -and $task.Exception.InnerException) {
            throw "$Stage failed: $($task.Exception.InnerException)"
        }
        throw
    }
    return $task.Result
}

if ($ListLanguages) {
    $ocrEngineType::AvailableRecognizerLanguages | ForEach-Object { $_.LanguageTag }
    exit 0
}

if (-not (Test-Path -LiteralPath $ImagePath -PathType Leaf)) {
    throw "Image file not found: $ImagePath"
}
$ImagePath = [System.IO.Path]::GetFullPath($ImagePath)

$engine = $ocrEngineType::TryCreateFromUserProfileLanguages()
if (-not $engine) {
    throw "No Windows OCR language is installed for the current user."
}

$file = Wait-WinRtOperation ($storageFileType::GetFileFromPathAsync($ImagePath)) $storageFileType "open image"
$stream = Wait-WinRtOperation ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) $randomAccessStreamType "open image stream"
$decoder = Wait-WinRtOperation ($bitmapDecoderType::CreateAsync($stream)) $bitmapDecoderType "decode image"
$bitmap = Wait-WinRtOperation ($decoder.GetSoftwareBitmapAsync()) $softwareBitmapType "convert image"
$result = Wait-WinRtOperation ($engine.RecognizeAsync($bitmap)) $ocrResultType "recognize text"
if ($WithLayout) {
    $layout = [PSCustomObject]@{
        Text = $result.Text
        Lines = @($result.Lines | ForEach-Object {
            $line = $_
            $left = [double]::PositiveInfinity
            $top = [double]::PositiveInfinity
            $right = 0.0
            $bottom = 0.0
            foreach ($word in $line.Words) {
                $bounds = $word.BoundingRect
                $left = [Math]::Min($left, $bounds.X)
                $top = [Math]::Min($top, $bounds.Y)
                $right = [Math]::Max($right, $bounds.X + $bounds.Width)
                $bottom = [Math]::Max($bottom, $bounds.Y + $bounds.Height)
            }
            [PSCustomObject]@{
                Text = $line.Text
                X = if ([double]::IsPositiveInfinity($left)) { 0 } else { $left }
                Y = if ([double]::IsPositiveInfinity($top)) { 0 } else { $top }
                Width = if ([double]::IsPositiveInfinity($left)) { 0 } else { $right - $left }
                Height = if ([double]::IsPositiveInfinity($top)) { 0 } else { $bottom - $top }
            }
        })
    }
    ConvertTo-Json -InputObject $layout -Compress -Depth 4
}
else {
    $result.Lines | ForEach-Object { $_.Text }
}
