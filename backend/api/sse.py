"""
SSE 进度流 API
"""
from fastapi import APIRouter, Request
from sse_starlette.sse import EventSourceResponse
import asyncio
import json
from typing import Optional

router = APIRouter(prefix="/api/tasks", tags=["sse"])

# 简单的内存事件存储（生产环境应使用 Redis）
_task_events: dict[str, list[dict]] = {}


def publish_event(task_id: str, event: dict):
    """发布事件"""
    if task_id not in _task_events:
        _task_events[task_id] = []
    _task_events[task_id].append(event)


async def event_generator(task_id: str, request: Request):
    """SSE 事件生成器"""
    while True:
        # 检查客户端是否断开
        if await request.is_disconnected():
            break
        
        # 获取事件
        if task_id in _task_events and _task_events[task_id]:
            event = _task_events[task_id].pop(0)
            yield {
                "event": event.get("event", "message"),
                "data": json.dumps(event.get("data", {}), ensure_ascii=False)
            }
        
        await asyncio.sleep(0.5)


@router.get("/{task_id}/stream")
async def stream_task_events(task_id: str, request: Request):
    """获取任务 SSE 进度流"""
    return EventSourceResponse(event_generator(task_id, request))
