Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
venvPyw = baseDir & "\IceScreenTouch\poc\poc2-ble-hid\.venv\Scripts\pythonw.exe"
If fso.FileExists(venvPyw) Then
    pyw = venvPyw
Else
    pyw = "pythonw.exe"
End If
extra = ""
For i = 0 To WScript.Arguments.Count - 1
    extra = extra & " """ & WScript.Arguments(i) & """"
Next
app = baseDir & "\app\main.py"
sh.CurrentDirectory = baseDir & "\app"
sh.Run """" & pyw & """ -X utf8 """ & app & """" & extra, 0, False
