param(
    [Parameter(Mandatory=$true)][string]$InputPath,
    [Parameter(Mandatory=$true)][string]$OutputPath,
    [Parameter(Mandatory=$true)][string]$PidPath
)
$ErrorActionPreference = 'Stop'
$word = $null
$document = $null
$probeDocument = $null
$ownedWord = $false
$originalConfirm = $null
$originalUpdate = $null
try {
    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public class ContractWordWindow {
    [DllImport("user32.dll")]
    public static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint processId);
}
'@
    $existing = @(Get-Process -Name WINWORD -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Id)
    $word = New-Object -ComObject Word.Application
    $word.Visible = $false
    $word.DisplayAlerts = 0
    $word.AutomationSecurity = 3
    $probeDocument = $word.Documents.Add()
    [uint32]$wordProcessId = 0
    [void][ContractWordWindow]::GetWindowThreadProcessId([IntPtr]$probeDocument.ActiveWindow.Hwnd, [ref]$wordProcessId)
    if ($wordProcessId -eq 0 -or $existing -contains [int]$wordProcessId) {
        throw 'Cannot create an isolated Word instance; existing Word windows are preserved.'
    }
    $ownedWord = $true
    [System.IO.File]::WriteAllText($PidPath, [string]$wordProcessId)
    $probeDocument.Close(0)
    [void][System.Runtime.InteropServices.Marshal]::FinalReleaseComObject($probeDocument)
    $probeDocument = $null
    $originalConfirm = $word.Options.ConfirmConversions
    $originalUpdate = $word.Options.UpdateLinksAtOpen
    $word.Options.ConfirmConversions = $false
    $word.Options.UpdateLinksAtOpen = $false
    $document = $word.Documents.Open($InputPath, $false, $true, $false)
    $document.SaveAs2($OutputPath, 16)
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    [Console]::Error.WriteLine($_.ScriptStackTrace)
    exit 1
} finally {
    if ($null -ne $probeDocument) {
        try { $probeDocument.Close(0) } catch {}
        [void][System.Runtime.InteropServices.Marshal]::FinalReleaseComObject($probeDocument)
    }
    if ($null -ne $document) {
        try { $document.Close(0) } catch {}
        [void][System.Runtime.InteropServices.Marshal]::FinalReleaseComObject($document)
    }
    if ($null -ne $word) {
        if ($ownedWord) {
            if ($null -ne $originalConfirm) { try { $word.Options.ConfirmConversions = $originalConfirm } catch {} }
            if ($null -ne $originalUpdate) { try { $word.Options.UpdateLinksAtOpen = $originalUpdate } catch {} }
        }
        if ($ownedWord) { try { $word.Quit(0) } catch {} }
        [void][System.Runtime.InteropServices.Marshal]::FinalReleaseComObject($word)
    }
    [GC]::Collect()
    [GC]::WaitForPendingFinalizers()
}
