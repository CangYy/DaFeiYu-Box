Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
boxRoot = fso.GetParentFolderName(WScript.ScriptFullName)
pyExe = boxRoot & "\runtime\python\Scripts\python.exe"
If Not fso.FileExists(pyExe) Then
  pyExe = boxRoot & "\runtime\python\python.exe"
End If
logDir = boxRoot & "\userdata\logs"
If Not fso.FolderExists(logDir) Then
  fso.CreateFolder(logDir)
End If
On Error Resume Next
shell.Environment("PROCESS").Remove "ELECTRON_RUN_AS_NODE"
On Error GoTo 0
shell.Environment("PROCESS")("DAFEIYU_BOX_ROOT") = boxRoot
shell.Environment("PROCESS")("DAFEIYU_BOX_USERDATA") = boxRoot & "\userdata"
shell.Environment("PROCESS")("PYTHONPATH") = boxRoot
shell.Environment("PROCESS")("PYTHONUTF8") = "1"
shell.Environment("PROCESS")("PYTHONUNBUFFERED") = "1"
shell.CurrentDirectory = boxRoot
cmd = "cmd.exe /c """"" & pyExe & """ -m engine.launcher.app_launcher --no-browser --port 3091 1>>""" & logDir & "\box-launcher.out.log"" 2>>""" & logDir & "\box-launcher.err.log"""""
shell.Run cmd, 0, False
