"""Agent HTTP 层。在线程池运行同步会话存储，并将存储异常映射为 HTTP 状态。"""

from asyncio import to_thread

from fastapi import HTTPException

from graph.session_manager import SessionBusy, SessionConflict, SessionNotFound


async def session_operation(operation, *args, **kwargs):
    """执行一次存储调用，保留事件循环处理其他请求。"""
    try:
        return await to_thread(operation, *args, **kwargs)
    except SessionNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SessionConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SessionBusy as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
