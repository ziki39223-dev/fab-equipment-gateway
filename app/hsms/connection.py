"""HSMS 连接层：帧收发、Select/Linktest 控制消息、数据消息请求/应答配对。"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Callable, Coroutine, Optional

from app.hsms.frame import (
    MAX_FRAME_LENGTH,
    STYPE_DATA,
    STYPE_DESELECT_REQ,
    STYPE_DESELECT_RSP,
    STYPE_LINKTEST_REQ,
    STYPE_LINKTEST_RSP,
    STYPE_SELECT_REQ,
    STYPE_SELECT_RSP,
    STYPE_SEPARATE_REQ,
    HsmsFrame,
    HsmsHeader,
)
from app.secs.items import Item
from app.secs.messages import SecsMessage

logger = logging.getLogger(__name__)

DataHandler = Callable[["HsmsLink", SecsMessage], Coroutine[None, None, None]]


@dataclass
class _Pending:
    future: asyncio.Future
    stream: Optional[int] = None
    function: Optional[int] = None
    stype: int = STYPE_DATA


class HsmsLink:
    """单条 TCP 连接上的 HSMS 会话，主动端/被动端通用。"""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        session_id: int = 0xFFFF,
        on_data: Optional[DataHandler] = None,
        on_close: Optional[Callable[["HsmsLink"], None]] = None,
    ) -> None:
        self.reader = reader
        self.writer = writer
        self.session_id = session_id
        self.on_data = on_data
        self.on_close = on_close
        self.established = False
        self.stats: dict[str, int] = {
            "tx_frames": 0,
            "rx_frames": 0,
            "tx_data": 0,
            "rx_data": 0,
            "timeouts": 0,
        }
        self._pending: dict[int, _Pending] = {}
        self._next_sys = 0
        self._write_lock = asyncio.Lock()
        self._closed = asyncio.Event()
        self._reader_task: Optional[asyncio.Task] = None
        self._data_tasks: set[asyncio.Task] = set()
        self._on_close_called = False

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    def _alloc_system_bytes(self) -> int:
        for _ in range(16):
            self._next_sys = (self._next_sys % 0x7FFFFFFE) + 1
            if self._next_sys not in self._pending:
                return self._next_sys
        raise RuntimeError("无法分配 system_bytes")

    def start(self) -> None:
        if self._reader_task is None:
            self._reader_task = asyncio.create_task(self._read_loop(), name="hsms-reader")

    async def wait_closed(self) -> None:
        await self._closed.wait()

    def _mark_closed(self) -> None:
        if self._closed.is_set():
            return
        self._closed.set()
        for pending in self._pending.values():
            if not pending.future.done():
                pending.future.set_exception(ConnectionError("HSMS 连接已断开"))
        self._pending.clear()
        try:
            self.writer.close()
        except Exception:
            pass
        if not self._on_close_called:
            self._on_close_called = True
            if self.on_close is not None:
                try:
                    self.on_close(self)
                except Exception:
                    logger.exception("HSMS on_close 回调异常")

    async def close(self) -> None:
        self._mark_closed()
        if self._reader_task is not None and not self._reader_task.done():
            self._reader_task.cancel()
            try:
                await self._reader_task
            except (asyncio.CancelledError, Exception):
                pass
        for task in list(self._data_tasks):
            task.cancel()

    async def _send_frame(self, frame: HsmsFrame) -> None:
        async with self._write_lock:
            if self.closed:
                raise ConnectionError("HSMS 连接已关闭")
            self.writer.write(frame.encode())
            await self.writer.drain()
        self.stats["tx_frames"] += 1
        if frame.header.stype == STYPE_DATA:
            self.stats["tx_data"] += 1

    async def _read_loop(self) -> None:
        try:
            while not self.closed:
                length_bytes = await self.reader.readexactly(4)
                length = int.from_bytes(length_bytes, "big")
                if length < 10 or length > MAX_FRAME_LENGTH:
                    raise ValueError(f"非法 HSMS 帧长度: {length}")
                payload = await self.reader.readexactly(length)
                frame = HsmsFrame.decode(payload)
                await self._handle_frame(frame)
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("HSMS 读循环异常")
        finally:
            self._mark_closed()
            for task in list(self._data_tasks):
                task.cancel()

    async def _handle_frame(self, frame: HsmsFrame) -> None:
        header = frame.header
        self.stats["rx_frames"] += 1

        if header.stype == STYPE_DATA:
            self.stats["rx_data"] += 1
            pending = self._pending.get(header.system_bytes)
            if (
                pending is not None
                and pending.stype == STYPE_DATA
                and pending.stream == header.stream
                and pending.function == header.function
            ):
                self._pending.pop(header.system_bytes, None)
                if not pending.future.done():
                    pending.future.set_result(frame)
                return
            msg = self._to_message(frame)
            if self.on_data is not None:
                task = asyncio.create_task(self._dispatch_data(msg))
                self._data_tasks.add(task)
                task.add_done_callback(self._data_tasks.discard)
            elif msg.w_bit:
                await self.reply(msg, 0, None)
            return

        if header.stype == STYPE_SELECT_REQ:
            rsp = HsmsFrame(
                HsmsHeader(
                    session_id=0xFFFF,
                    stype=STYPE_SELECT_RSP,
                    system_bytes=header.system_bytes,
                )
            )
            await self._send_frame(rsp)
            return

        if header.stype in (STYPE_SELECT_RSP, STYPE_LINKTEST_RSP, STYPE_DESELECT_RSP):
            pending = self._pending.get(header.system_bytes)
            if pending is not None and pending.stype == header.stype:
                self._pending.pop(header.system_bytes, None)
                if not pending.future.done():
                    pending.future.set_result(frame)
            return

        if header.stype == STYPE_LINKTEST_REQ:
            rsp = HsmsFrame(
                HsmsHeader(
                    session_id=0xFFFF,
                    stype=STYPE_LINKTEST_RSP,
                    system_bytes=header.system_bytes,
                )
            )
            await self._send_frame(rsp)
            return

        if header.stype == STYPE_DESELECT_REQ:
            rsp = HsmsFrame(
                HsmsHeader(
                    session_id=0xFFFF,
                    stype=STYPE_DESELECT_RSP,
                    system_bytes=header.system_bytes,
                )
            )
            await self._send_frame(rsp)
            return

        if header.stype == STYPE_SEPARATE_REQ:
            self._mark_closed()
            return

    async def _dispatch_data(self, msg: SecsMessage) -> None:
        if self.on_data is None:
            return
        try:
            await self.on_data(self, msg)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("处理数据消息失败: S%dF%d", msg.stream, msg.function)
            if msg.w_bit and not self.closed:
                try:
                    await self.reply(msg, 0, None)
                except Exception:
                    pass

    @staticmethod
    def _to_message(frame: HsmsFrame) -> SecsMessage:
        body = Item.decode(frame.body)[0] if frame.body else None
        return SecsMessage(
            stream=frame.header.stream,
            function=frame.header.function,
            body=body,
            w_bit=frame.header.w_bit,
            p_bit=frame.header.p_bit,
            device_id=frame.header.session_id,
            system_bytes=frame.header.system_bytes,
        )

    async def select(self, timeout: float = 5.0) -> None:
        loop = asyncio.get_running_loop()
        sys_bytes = self._alloc_system_bytes()
        fut = loop.create_future()
        self._pending[sys_bytes] = _Pending(future=fut, stype=STYPE_SELECT_RSP)
        try:
            frame = HsmsFrame(
                HsmsHeader(
                    session_id=0xFFFF,
                    stype=STYPE_SELECT_REQ,
                    system_bytes=sys_bytes,
                )
            )
            await self._send_frame(frame)
            try:
                rsp = await asyncio.wait_for(fut, timeout=timeout)
            except asyncio.TimeoutError:
                self.stats["timeouts"] += 1
                raise
            if rsp.header.function != 0:
                raise ConnectionError(f"HSMS Select 被拒绝，状态码 {rsp.header.function}")
        finally:
            self._pending.pop(sys_bytes, None)

    async def linktest(self, timeout: float = 5.0) -> None:
        loop = asyncio.get_running_loop()
        sys_bytes = self._alloc_system_bytes()
        fut = loop.create_future()
        self._pending[sys_bytes] = _Pending(future=fut, stype=STYPE_LINKTEST_RSP)
        try:
            frame = HsmsFrame(
                HsmsHeader(
                    session_id=0xFFFF,
                    stype=STYPE_LINKTEST_REQ,
                    system_bytes=sys_bytes,
                )
            )
            await self._send_frame(frame)
            try:
                await asyncio.wait_for(fut, timeout=timeout)
            except asyncio.TimeoutError:
                self.stats["timeouts"] += 1
                raise
        finally:
            self._pending.pop(sys_bytes, None)

    async def send_data(
        self,
        stream: int,
        function: int,
        body: Optional[Item] = None,
        *,
        w_bit: bool = False,
        p_bit: bool = True,
        system_bytes: Optional[int] = None,
        device_id: Optional[int] = None,
    ) -> int:
        sys_bytes = system_bytes if system_bytes is not None else self._alloc_system_bytes()
        frame = HsmsFrame(
            HsmsHeader(
                session_id=self.session_id if device_id is None else device_id,
                stream=stream,
                function=function,
                p_bit=p_bit,
                w_bit=w_bit,
                stype=STYPE_DATA,
                system_bytes=sys_bytes,
            ),
            body.encode() if body is not None else b"",
        )
        await self._send_frame(frame)
        return sys_bytes

    async def request(
        self,
        stream: int,
        function: int,
        body: Optional[Item] = None,
        *,
        timeout: float = 5.0,
    ) -> SecsMessage:
        loop = asyncio.get_running_loop()
        sys_bytes = self._alloc_system_bytes()
        fut = loop.create_future()
        self._pending[sys_bytes] = _Pending(
            future=fut, stream=stream, function=(function + 1) & 0xFF
        )
        try:
            await self.send_data(stream, function, body, w_bit=True, p_bit=True, system_bytes=sys_bytes)
            try:
                frame = await asyncio.wait_for(fut, timeout=timeout)
            except asyncio.TimeoutError:
                self.stats["timeouts"] += 1
                raise
            return self._to_message(frame)
        finally:
            self._pending.pop(sys_bytes, None)

    async def reply(self, msg: SecsMessage, function: int, body: Optional[Item] = None) -> None:
        await self.send_data(
            msg.stream,
            function,
            body,
            w_bit=False,
            p_bit=True,
            system_bytes=msg.system_bytes,
            device_id=msg.device_id,
        )
