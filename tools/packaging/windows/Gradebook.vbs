' Start Gradebook.cmd with no console window (0 = hidden, False = don't wait).
Option Explicit
Dim shell, fso, here
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
here = fso.GetParentFolderName(WScript.ScriptFullName)
' cmd /c ""path"" : the outer pair is stripped, so a path with spaces survives.
shell.Run "cmd.exe /c """"" & here & "\Gradebook.cmd""""", 0, False
