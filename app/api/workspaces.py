"""工作区相关接口（契约 C1：成员一）。

今天的 9 条路径里**没有**纯工作区接口——所有 /workspaces/{wid}/... 的路径
都落在 knowledge-bases / documents / search 三个文件里。本文件先占位，
成员一后续在这里加"列出我的工作区""成员管理"等接口。
"""

from fastapi import APIRouter

router = APIRouter(prefix="/workspaces", tags=["workspaces"])

# TODO(成员一)：工作区列表、成员管理，契约 D1 今天不要求，暂不实现。
#   参考 Day1 04 的 T46（工作区页）与 03 §6.2 模块一职责。
