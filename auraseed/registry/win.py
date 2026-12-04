try:
    import winreg
except ImportError:
    winreg = None  # type: ignore[assignment]

from auraseed.registry.base import BaseOSRegistryAdapter


class WindowsRegistryAdapter(BaseOSRegistryAdapter):
    """
    Windows PEP 514 (HKCU\\Software\\Python\\PythonCore) and HKCU\\Environment writer.
    """

    def register_environment(self, env_name: str, env_path: str) -> None:
        if winreg is None:
            return
        safe_name = env_name.replace("\\", "_").replace("/", "_")
        try:
            key_path = rf"Software\Python\PythonCore\AuraSeed\Environments\{safe_name}"
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                with winreg.CreateKey(key, "InstallPath") as install_path_key:
                    winreg.SetValue(install_path_key, "", winreg.REG_SZ, env_path)

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_READ | winreg.KEY_SET_VALUE
            ) as env_key:
                winreg.SetValueEx(
                    env_key, f"AURASEED_ENV_{safe_name.upper()}", 0, winreg.REG_SZ, env_path
                )
        except OSError:
            pass

    def unregister_environment(self, env_name: str) -> None:
        if winreg is None:
            return
        safe_name = env_name.replace("\\", "_").replace("/", "_")
        try:
            key_path = rf"Software\Python\PythonCore\AuraSeed\Environments\{safe_name}"
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key_path + r"\InstallPath")
            except OSError:
                pass
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key_path)
            except OSError:
                pass

            try:
                with winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER,
                    "Environment",
                    0,
                    winreg.KEY_READ | winreg.KEY_SET_VALUE,
                ) as env_key:
                    winreg.DeleteValue(env_key, f"AURASEED_ENV_{safe_name.upper()}")
            except OSError:
                pass
        except OSError:
            pass
