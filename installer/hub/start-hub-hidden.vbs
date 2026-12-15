' MedicalRadar hub: start start-hub.bat with no window (Startup shortcut runs this).
Set sh = CreateObject("WScript.Shell")
folder = CreateObject("Scripting.FileSystemObject").GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = folder
sh.Run "cmd.exe /c """ & folder & "\start-hub.bat""", 0, False
