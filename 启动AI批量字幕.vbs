Option Explicit
Dim fso, shell, root, app
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
root = fso.GetParentFolderName(WScript.ScriptFullName)
app = fso.BuildPath(root, "app.py")

If Not fso.FileExists(app) Then
    MsgBox "app.py was not found next to this launcher.", 16, "AI Batch Subtitles"
    WScript.Quit 1
End If

shell.CurrentDirectory = root
On Error Resume Next
shell.Run "pyw.exe -3.14 """ & app & """", 0, False
If Err.Number <> 0 Then
    MsgBox "Unable to start the application. Please run the diagnostic .cmd launcher for details." & vbCrLf & Err.Description, 16, "AI Batch Subtitles"
End If
