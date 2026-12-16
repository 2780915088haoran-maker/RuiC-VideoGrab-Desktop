"""App-owned UI preferences, independent of WebView ports/private sessions."""
import json
from pathlib import Path
import threading
from .douyin_session import _atomic_json

THEMES = ('system','light','dark')
SCAN_LIMITS = (20, 100, 500, 2000, 5000)


def _creator_pins(value):
    """Keep the user's order and accept pins saved by earlier versions."""
    pins = []
    keys = set()
    for pin in value if isinstance(value, list) else ():
        key = pin.get('key') if isinstance(pin, dict) else pin
        if not isinstance(key, str) or not key or key in keys:
            continue
        if isinstance(pin, dict):
            pin = {name: pin[name] for name in ('key', 'name', 'platform', 'profile_url', 'author_avatar')
                   if isinstance(pin.get(name), str)}
        keys.add(key)
        pins.append(pin)
    return pins


class UiPreferences:
    def __init__(self,path):
        self.path=Path(path)
        self._lock=threading.RLock()

    def _load(self, *, writable=False):
        try:
            value=json.loads(self.path.read_text(encoding='utf-8'))
            if isinstance(value,dict): return value
            if writable: raise ValueError('偏好设置文件格式无效')
            return {}
        except FileNotFoundError:
            return {}
        except (OSError,ValueError):
            if writable: raise
            return {}

    @staticmethod
    def _public(value):
        theme = value.get('theme')
        limit = value.get('scan_limit')
        pinned = value.get('pinned_creators')
        grouping = value.get('library_grouping')
        return {
            'theme': theme if theme in THEMES else 'system',
            'scan_limit': limit if type(limit) is int and limit in SCAN_LIMITS else 500,
            'interactive_scan': value.get('interactive_scan') is True,
            'library_grouping': grouping if grouping in ('time', 'creator') else 'time',
            'pinned_creators': _creator_pins(pinned),
            'removed_creators': {k:v for k,v in value.get('removed_creators',{}).items()
                                 if isinstance(k,str) and type(v) is int} if isinstance(value.get('removed_creators'),dict) else {},
        }

    def get(self):
        with self._lock:
            return self._public(self._load())

    def remove_creator(self, key, pin_keys, stamp):
        with self._lock:
            value = self._load(writable=True)
            public = self._public(value)
            if public['removed_creators'].get(key, -1) >= stamp:
                return public
            public['removed_creators'][key] = stamp
            value['removed_creators'] = public['removed_creators']
            value['pinned_creators'] = [p for p in public['pinned_creators']
                if (p.get('key') if isinstance(p,dict) else p) not in pin_keys]
            _atomic_json(self.path,value)
            return self._public(value)

    def update(self, *, theme=None, scan_limit=None, interactive_scan=None, pinned_creators=None,
               library_grouping=None):
        with self._lock:
            value = self._load(writable=True)
            changes = {key: item for key, item in (
                ('theme', theme), ('scan_limit', scan_limit), ('interactive_scan', interactive_scan),
                ('pinned_creators', pinned_creators), ('library_grouping', library_grouping)
            ) if item is not None}
            if changes:
                value.update(changes)
                _atomic_json(self.path, value)
            return self._public(value)


def system_dark_mode():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,r'Software\Microsoft\Windows\CurrentVersion\Themes\Personalize') as key:
            return winreg.QueryValueEx(key,'AppsUseLightTheme')[0] == 0
    except (ImportError,OSError):
        return False


def initial_background(data_dir):
    theme=UiPreferences(Path(data_dir)/'ui-preferences.json').get()['theme']
    dark=theme=='dark' or (theme=='system' and system_dark_mode())
    return '#1c1c1e' if dark else '#ffffff'
