# 插件存储

## 简单 KV 存储

进程内插件通过 `self.context.storage` 持久化键值对。每个插件有独立的存储空间，同一插件的所有会话共享这份数据。如果要按会话保存状态，可以把 `event.unified_msg_origin` 放进键名。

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
        yield event.plain_result("欢迎回来！" if greeted else "你好！")
```

| 方法 | 行为 |
| --- | --- |
| `await storage.get(key, default=None)` | 读取值。只有键不存在时才返回 `default`。 |
| `await storage.set(key, value)` | 用字符串作为键，写入或覆盖一个 JSON 值。 |
| `await storage.update(key, fn, default=None)` | 以原子方式将值替换为 `fn(当前值)`，并返回新值。键不存在时，`fn` 会收到 `default`。 |
| `await storage.delete(key)` | 删除指定的键值对。 |
| `await storage.has(key)` | 判断键是否存在。已存入 `None` 的键仍返回 `True`。 |
| `await storage.clear()` | 清空当前插件的全部 KV 数据，涵盖所有会话。 |
| `await storage.keys()` | 返回按键名升序排列的字符串列表。 |
| `await storage.items()` | 返回按键名升序排列的 `(key, value)` 元组列表。 |
| `await storage.count()` | 返回键值对总数。 |

多个插件共享 `Context`。请在插件作用域内获取 `self.context.storage`，例如在 `initialize()` 或消息处理器中。需要在其他回调中访问时，可以在 `initialize()` 中保存 `self.storage = self.context.storage`，回调中直接使用这个已绑定到当前插件的对象。

从 AstrBot v4.9.2 开始提供的 `self.get_kv_data(key, default)`、`self.put_kv_data(key, value)` 和 `self.delete_kv_data(key)` 与 `self.context.storage` 共用同一份数据，无需迁移。

### 原子更新

先 `get()` 再 `set()` 不是原子操作。两个处理器可能读到同一个旧值，后一次写入会覆盖前一次的结果。如果新值取决于当前值，例如计数、配额和冷却时间，请使用 `update()`：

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
    ...  # 没有写入任何数据
```

- `fn` 必须是普通函数，不能是 `async def`。它执行时数据库处于写锁定状态，请保持简短，把耗时操作放在调用之前或之后。
- 如果 `fn` 抛出异常，已存储的值保持不变，异常会传给调用方。
- 原子性保证涵盖同一进程内的所有处理器、插件热重载，以及对同一数据库调用 `update()` 的其他进程。每次调用只针对一个键。
- 其他进程中的 `get()` 仍可能返回该进程缓存的旧值。
- 取消调用方不会撤回已进入队列的更新。

使用旧方法的插件可以调用 `self.update_kv_data(key, fn, default)`。

## 存储大文件规范

为了规范插件存储大文件的行为，请将大文件存储于 `data/plugin_data/{plugin_name}/` 目录下。

你可以通过以下代码获取插件数据目录：

```py
from pathlib import Path
# AstrBot v4.30.0 之前的导入方式：
# from astrbot.core.utils.astrbot_path import get_astrbot_data_path
from astrbot.api.util import get_astrbot_data_path

plugin_data_path = (
    Path(get_astrbot_data_path()) / "plugin_data" / self.name
)  # self.name 为插件名称，在 v4.9.2 及以上版本可用，低于此版本请自行指定插件名称
```
