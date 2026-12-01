Option Explicit
Dim fso, shell, root, app
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
root = fso.GetParentFolderName(WScript.ScriptFullName)
app = fso.BuildPath(root, "app.py")
If Not fso.FileExists(app) Then
    MsgBox "app.py not found.", 16, "Hy-MT2"
    WScript.Quit 1
End If
shell.CurrentDirectory = root
shell.Run "pyw.exe -3.14 """ & app & """ --start-translator", 0, False
