# Plugin Storage

## Simple KV Storage

In-process plugins can persist key-value pairs through `self.context.storage`. Each plugin has its own store shared across all its sessions. For per-session state, include `event.unified_msg_origin` in the key.

```py
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Star


class Main(Star):
    @filter.command("hello")
    async def hello(self, event: AstrMessageEvent):
        storage = self.context.storage
        key = f"greeted:{event.unified_msg_origin}"
        greeted = await storage.get(key, False)
        await storage.set(key, True)
        yield event.plain_result("Welcome back!" if greeted else "Hello!")
```

| Method | Behavior |
| --- | --- |
| `await storage.get(key, default=None)` | Returns the stored value, or `default` only if the key is missing. |
| `await storage.set(key, value)` | Stores a JSON value under a string key, replacing any previous value. |
| `await storage.update(key, fn, default=None)` | Atomically replaces the value with `fn(current)` and returns the new value. `fn` receives `default` if the key is missing. |
| `await storage.delete(key)` | Removes one key-value pair. |
| `await storage.has(key)` | Returns `True` if the key exists, even when the stored value is `None`. |
| `await storage.clear()` | Removes all key-value pairs for this plugin across all its sessions. |
| `await storage.keys()` | Returns a list of strings sorted by key in ascending order. |
| `await storage.items()` | Returns a list of `(key, value)` tuples sorted by key in ascending order. |
| `await storage.count()` | Returns the number of key-value pairs. |

Plugins share a `Context`. Access `self.context.storage` within your plugin's scope, such as in `initialize()` or a message handler. To use the store in another callback, save `self.storage = self.context.storage` in `initialize()`. The saved handle stays bound to your plugin.

The existing `self.get_kv_data(key, default)`, `self.put_kv_data(key, value)`, and `self.delete_kv_data(key)` methods, available since AstrBot v4.9.2, share the same data with `self.context.storage`. No migration is needed.

### Atomic Updates

Separate `get()` and `set()` calls are not atomic. Two handlers can read the same value, and the later write then discards the earlier one. Use `update()` when the new value depends on the current one, such as for counters, quotas, and cooldowns:

```py
class QuotaExceeded(Exception):
    pass


def claim(used: int) -> int:
    if used >= 10:
        raise QuotaExceeded
    return used + 1


try:
    used = await self.context.storage.update("quota", claim, default=0)
except QuotaExceeded:
    ...  # Nothing was written.
```

- `fn` must be a regular function, not `async def`. It runs while the database is locked for writing, so keep it fast and do slow work before or after the call.
- If `fn` raises, the stored value stays the same and the exception reaches the caller.
- The guarantee covers all handlers in the process, plugin hot reloads, and other processes that call `update()` on the same database. It covers one key per call.
- A `get()` in another process may still return a value cached there.
- Cancelling the caller does not withdraw an update that is already queued.

Plugins that use the older methods can call `self.update_kv_data(key, fn, default)`.

## Large File Storage Convention

To keep large file handling consistent, store large files under `data/plugin_data/{plugin_name}/`.

You can fetch the plugin data directory with:

```py
from pathlib import Path
# Before AstrBot v4.30.0:
# from astrbot.core.utils.astrbot_path import get_astrbot_data_path
from astrbot.api.util import get_astrbot_data_path

plugin_data_path = (
    Path(get_astrbot_data_path()) / "plugin_data" / self.name
)  # self.name is the plugin name; available in v4.9.2 and above. For lower versions, specify the plugin name yourself.
```
