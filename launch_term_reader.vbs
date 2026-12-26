Set objShell = CreateObject("WScript.Shell")
Set objFSO = CreateObject("Scripting.FileSystemObject")
strDir = objFSO.GetParentFolderName(WScript.ScriptFullName)
strPythonW = strDir & "\.venv\Scripts\pythonw.exe"
If objFSO.FileExists(strPythonW) Then
    objShell.CurrentDirectory = strDir
    objShell.Run """" & strPythonW & """ -m term_reader", 0, False
Else
    MsgBox "TermReader virtual environment not found at: " & strPythonW & vbCrLf & "Run 'uv sync' inside " & strDir & " first.", vbExclamation, "TermReader"
End If
