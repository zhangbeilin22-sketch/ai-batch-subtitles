Option Explicit
Dim shell, fso, root, exe
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
root = fso.BuildPath(fso.GetParentFolderName(WScript.ScriptFullName), "SubtitleEdit")
exe = fso.BuildPath(root, "SubtitleEdit.exe")
If Not fso.FileExists(exe) Then
    MsgBox "Subtitle Edit was not found at " & exe, 16, "AI Batch Subtitles"
    WScript.Quit 1
End If
shell.Environment("PROCESS")("GGML_CUDA_NO_VMM") = "1"
shell.CurrentDirectory = root
shell.Run """" & exe & """", 1, False
