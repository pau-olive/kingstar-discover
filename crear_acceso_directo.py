"""Create a Windows desktop shortcut for KingStar Discover."""
import os
import sys

def create_shortcut():
    try:
        import winreg
        # pythoncom / win32com should be available via pywin32; fallback to VBS
    except ImportError:
        pass

    app_dir = os.path.dirname(os.path.abspath(__file__))
    exe_path = os.path.join(app_dir, "KingStarDiscover.exe")
    icon_path = os.path.join(app_dir, "assets", "kingstar.ico")
    desktop = os.path.join(os.environ.get("USERPROFILE", ""), "Desktop")

    if not os.path.isdir(desktop):
        desktop = os.path.join(os.environ.get("HOMEDRIVE", "C:"),
                               os.environ.get("HOMEPATH", "\\Users\\Public"),
                               "Desktop")

    shortcut_path = os.path.join(desktop, "KingStar Discover.lnk")

    # Use VBScript to create shortcut (works without pywin32)
    vbs = f'''Set oWS = WScript.CreateObject("WScript.Shell")
Set oLink = oWS.CreateShortcut("{shortcut_path}")
oLink.TargetPath = "{exe_path}"
oLink.WorkingDirectory = "{app_dir}"
oLink.IconLocation = "{icon_path}"
oLink.Description = "KingStar Discover - Descubrimiento de proveedores"
oLink.Save
'''
    vbs_path = os.path.join(app_dir, "_create_shortcut.vbs")
    try:
        with open(vbs_path, "w", encoding="utf-8") as f:
            f.write(vbs)
        os.system(f'cscript //nologo "{vbs_path}"')
        os.remove(vbs_path)

        if os.path.exists(shortcut_path):
            print(f"Acceso directo creado: {shortcut_path}")
        else:
            print(f"AVISO: No se pudo crear el acceso directo en {desktop}")
    except Exception as e:
        print(f"Error creando acceso directo: {e}")


if __name__ == "__main__":
    create_shortcut()
