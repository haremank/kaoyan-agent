"""routers 共享工具（OPT-20261123-01A）：运行时取 api 模块属性。

read.py / threads.py 此前各有一份逐字节相同的 `_api()`；收敛到本模块后行为
不变——处理器仍必须在**调用时**取 `kaoyan_agent.api` 属性，不能在注册时绑定，
否则测试的 monkeypatch 补丁面（`api._DB`/`api._db` 等）会失效。
"""
from __future__ import annotations


def _api():
    # 运行时导入，避免 api.py ↔ routers 的循环导入
    from .. import api
    return api
