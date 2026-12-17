# ChatManager

`ChatManager` 管理运行中的 `ChatObject` 实例，提供清理、查找和注册功能。

## 概述

`ChatManager` 是 `BaseChatManager` 的默认实现。它是一个数据类，维护两个数据结构：

- `running_chat_object`：将会话 ID 映射到活跃 `ChatObject` 实例列表的字典
- `running_chat_object_id2map`：将流 ID 映射到 `ChatObjectMeta` 元数据快照的字典

会话表的上限由构造参数 `max_sessions` 控制（默认 `1024`）。超过该上限时，最久未活跃且没有运行中轮次的会话会被整个丢弃，其已完成轮次的记录也随之不可查。

全局单例 `chat_manager` 可供方便使用。

## 属性

| 属性                         | 类型                          | 描述                            |
| ---------------------------- | ----------------------------- | ------------------------------- |
| `running_chat_object`        | `dict[str, list[ChatObject]]` | 按会话 ID 分组的活跃聊天对象    |
| `running_chat_object_id2map` | `dict[str, ChatObjectMeta]`   | 按流 ID 索引的元数据快照        |
| `max_sessions`               | `int`                         | 同时追踪的会话数（默认 `1024`） |
| `_lock`                      | `aiologic.Lock`               | 线程安全的异步锁                |

## 方法

### `clean_obj(k: str, maxitems: int = 10) -> bool`

清理指定键下的聊天对象：未完成的轮次始终保留，已完成的轮次最多保留 `maxitems` 个，并保持原有顺序；清空后该会话键会被删除。

**参数：**

- `k` (`str`)：会话 ID 键
- `maxitems` (`int`, 可选)：保留的已完成对象数量，不可为负数。默认 `10`

**返回：** `bool` — 有对象被移除则返回 `True`，否则返回 `False`

### `get_all_objs() -> list[ChatObjectMeta]`

获取所有会话中所有运行中聊天对象的元数据。

**返回：** `list[ChatObjectMeta]` — 全部运行中聊天对象元数据快照的列表

### `get_objs(session_id: str) -> list[ChatObject]`

获取给定会话 ID 的所有活跃聊天对象。

**参数：**

- `session_id` (`str`)：用户会话 ID

**返回：** `list[ChatObject]` — 该会话的聊天对象列表（副本）。已完成的轮次在被后续轮次裁剪前仍可查到；未知会话返回空列表，且不会产生新的状态记录。

### `async clean_chat_objects(maxitems: int = 10) -> None`

异步清理所有会话中的全部运行中聊天对象，每个会话限制为 `maxitems` 个。

**参数：**

- `maxitems` (`int`, 可选)：每个会话最多保留的对象数。默认 `10`

### `async add_chat_object(chat_object: ChatObject) -> None`

向管理器注册新的 `ChatObject` 实例。创建元数据快照，并把对象插入该会话列表的开头。超过 `max_sessions`（构造参数，默认 `1024`）时，最久未活跃且没有运行中对象的会话会被整个丢弃，其已完成轮次的记录也随之不可查。

**参数：**

- `chat_object` (`ChatObject`)：要注册的聊天对象实例

### `release(chat_object: ChatObject) -> None`

轮次结束时由 `ChatObject._entry` 调用，正常完成与异常退出都会触发。默认实现会移除实时元数据快照并执行泄漏检查；已完成的对象本身会保留到被裁剪为止。

**参数：**

- `chat_object` (`ChatObject`)：刚结束轮次的聊天对象

## 扩展管理器

`ChatObject` 只依赖抽象协议 `BaseChatManager`，不依赖本类。未指定时自动绑定全局 `ChatManager`；也可以按聊天对象注入任意子类，由其自行决定保留与淘汰策略：

```python
from amrita_core.chatmanager import BaseChatManager, ChatObject


class TtlChatManager(BaseChatManager):
    """仅在会话仍活跃时保留已完成的轮次。"""

    ...


chat = ChatObject(..., chat_man=TtlChatManager())
```

`release()` 必须保持同步且不得抛出异常：它运行在聊天流水线的 `finally` 块中。

## 全局实例

有一个预先初始化好的全局单例：

```python
from amrita_core.chatmanager import chat_manager

# 直接使用
all_objects = chat_manager.get_all_objs()
```
