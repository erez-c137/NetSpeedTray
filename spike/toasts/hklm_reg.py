"""Elevated helper: register / remove HKLM\\Software\\Classes\\AppUserModelId\\<id> (what a per-machine Inno [Registry]
entry would write). Spike only.  hklm_reg.py add|del AUMID [DISPLAYNAME ICON]"""
import sys
import winreg

op, aumid = sys.argv[1], sys.argv[2]
path = "Software\\Classes\\AppUserModelId\\" + aumid
if op == "add":
    k = winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, path, 0, winreg.KEY_ALL_ACCESS | winreg.KEY_WOW64_64KEY)
    winreg.SetValueEx(k, "DisplayName", 0, winreg.REG_SZ, sys.argv[3])
    winreg.SetValueEx(k, "IconUri", 0, winreg.REG_SZ, sys.argv[4])
else:
    winreg.DeleteKeyEx(winreg.HKEY_LOCAL_MACHINE, path, winreg.KEY_WOW64_64KEY)
with open(r"D:\Scratch\toast-spike\hklm_reg.log", "a") as f:
    f.write(f"{op} {aumid} ok\n")
