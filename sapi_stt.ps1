$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$WavPath = '__WAV_PATH__'
Add-Type -AssemblyName System.Speech
$culture = [System.Globalization.CultureInfo]::GetCultureInfo('zh-CN')
$rec = New-Object System.Speech.Recognition.SpeechRecognitionEngine($culture)
$rec.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar))
$rec.SetInputToWaveFile($WavPath)
$texts = @()
while ($true) {
    try {
        $r = $rec.Recognize()
    } catch {
        break
    }
    if ($null -eq $r) { break }
    if ($r.Text) { $texts += $r.Text }
}
$rec.Dispose()
[Console]::Out.Write(($texts -join ''))
