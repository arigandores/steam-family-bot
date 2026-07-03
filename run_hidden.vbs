' Запускает run.bat полностью скрыто (без консольного окна).
' Именно этот файл нужно указывать в Планировщике задач.
Dim shell, fso, here
Set fso = CreateObject("Scripting.FileSystemObject")
here = fso.GetParentFolderName(WScript.ScriptFullName)
Set shell = CreateObject("WScript.Shell")
' 0 = окно скрыто, False = не ждать завершения
shell.Run "cmd /c """ & here & "\run.bat""", 0, False
