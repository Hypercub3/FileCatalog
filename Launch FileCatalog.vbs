Option Explicit

Dim fso, shell, rootDir, mainPy, venvPythonW, venvPython, cmd, arg, argsStr
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

' Resolve all paths relative to this script's folder so the folder can be moved anywhere
rootDir = fso.GetParentFolderName(WScript.ScriptFullName)
mainPy = fso.BuildPath(rootDir, "main.py")

If Not fso.FileExists(mainPy) Then
    MsgBox "Could not find main.py in:" & vbCrLf & rootDir, vbCritical, "FileCatalog"
    WScript.Quit 1
End If

argsStr = ""
For Each arg In WScript.Arguments
    argsStr = argsStr & " """ & Replace(arg, """", """""") & """"
Next

venvPythonW = fso.BuildPath(rootDir, ".venv\Scripts\pythonw.exe")
venvPython = fso.BuildPath(rootDir, ".venv\Scripts\python.exe")

If fso.FileExists(venvPythonW) Then
    cmd = """" & venvPythonW & """ """ & mainPy & """" & argsStr
ElseIf fso.FileExists(venvPython) Then
    cmd = """" & venvPython & """ """ & mainPy & """" & argsStr
Else
    cmd = "pythonw.exe """ & mainPy & """" & argsStr
End If

shell.CurrentDirectory = rootDir
' 0 = completely hidden window, False = exit VBScript immediately without waiting
shell.Run cmd, 0, False
