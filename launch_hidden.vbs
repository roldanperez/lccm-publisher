' LCCM Publisher silent launcher — starts the web app with NO terminal window.
' Double-click this (or the Desktop shortcut) instead of run_app.bat.
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
folder = fso.GetParentFolderName(WScript.ScriptFullName)
shell.CurrentDirectory = folder
' Try pythonw (windowless) first; fall back to python.
cmd = "cmd /c where pythonw >nul 2>nul"
code = shell.Run(cmd, 0, True)
If code = 0 Then
    shell.Run "pythonw main.py", 0, False
Else
    shell.Run "python main.py", 0, False
End If
