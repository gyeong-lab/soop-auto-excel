import asyncio
import logging
import ssl
from typing import Any, Awaitable, Callable, Dict, Optional

import httpx
import websockets

logger = logging.getLogger("soop_connector")

ESC_TAB = b"\x1b\t"
SEP = "\x0c"

# SOOP WebSocket packet command codes
CMD_PING = "0000"
CMD_CONNECT = "0001"
CMD_JOIN = "0002"
CMD_CHAT = "0005"
CMD_BALLOON = "0018"
CMD_ADBALLOON = "0033"


def build_packet(cmd: str, body: str) -> bytes:
    """Build a SOOP WebSocket protocol packet."""
    body_bytes = body.encode("utf-8")
    header = f"{cmd}{len(body_bytes):06d}00".encode("ascii")
    return ESC_TAB + header + body_bytes


def parse_packet(raw: bytes | str) -> Optional[Dict[str, Any]]:
    """Parse an incoming SOOP WebSocket packet into cmd and parts."""
    if isinstance(raw, str):
        raw_bytes = raw.encode("utf-8", errors="ignore")
    else:
        raw_bytes = raw

    if not raw_bytes.startswith(ESC_TAB) or len(raw_bytes) < 14:
        return None

    cmd = raw_bytes[2:6].decode("ascii", errors="ignore")
    payload = raw_bytes[14:].decode("utf-8", errors="replace")
    parts = payload.split(SEP)
    return {"cmd": cmd, "parts": parts, "raw": payload}


class SoopConnector:
    """Async SOOP (AfreecaTV) live info & balloon/chat WebSocket client."""

    def __init__(
        self,
        on_balloon: Callable[[str, str, int, str], Awaitable[None]],
        on_chat: Optional[Callable[[str, str, str], Awaitable[None]]] = None,
        on_status: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
    ) -> None:
        self.on_balloon = on_balloon
        self.on_chat = on_chat
        self.on_status = on_status

        self._task: Optional[asyncio.Task] = None
        self._stop_event = asyncio.Event()
        self.streamer_id: str = ""
        self.status: str = "disconnected"  # disconnected | connecting | connected | offline | error
        self.message: str = "대기 중"
        self.channel_title: str = ""
        self.bj_nick: str = ""

    def get_status(self) -> Dict[str, Any]:
        return {
            "streamer_id": self.streamer_id,
            "status": self.status,
            "message": self.message,
            "channel_title": self.channel_title,
            "bj_nick": self.bj_nick,
        }

    async def _emit_status(self, status: str, message: str) -> None:
        self.status = status
        self.message = message
        if self.on_status:
            await self.on_status(self.get_status())

    async def fetch_live_info(self, streamer_id: str) -> Dict[str, Any]:
        url = "https://live.sooplive.co.kr/afreeca/player_live_api.php"
        data = {
            "bid": streamer_id,
            "bno": "",
            "type": "live",
            "confirm_adult": "false",
            "player_type": "html5",
            "mode": "landing",
            "from_api": "0",
            "pwd": "",
            "stream_type": "common",
            "quality": "HD",
        }
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Referer": f"https://play.sooplive.co.kr/{streamer_id}",
        }
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(url, data=data, headers=headers)
            resp.raise_for_status()
            return resp.json()

    async def start(self, streamer_id: str) -> None:
        await self.stop()
        self.streamer_id = streamer_id.strip()
        if not self.streamer_id:
            await self._emit_status("error", "스트리머 ID를 입력해주세요.")
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
        self.channel_title = ""
        self.bj_nick = ""
        await self._emit_status("disconnected", "연결이 중지되었습니다.")

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self._emit_status("connecting", f"{self.streamer_id} 방송 정보 조회 중...")
                info = await self.fetch_live_info(self.streamer_id)
                channel = info.get("CHANNEL", {})
                result = int(channel.get("RESULT", 0))

                if result != 1:
                    self.channel_title = ""
                    self.bj_nick = channel.get("BJNICK", "")
                    await self._emit_status(
                        "offline",
                        f"{self.streamer_id} 방송이 현재 오프라인이거나 접근할 수 없습니다. (15초 후 재시도)",
                    )
                    await asyncio.sleep(15)
                    continue

                ch_domain = channel.get("CHDOMAIN", "")
                ch_pt = int(channel.get("CHPT", 0))
                chat_no = str(channel.get("CHATNO", ""))
                ftk = str(channel.get("FTK", ""))
                self.channel_title = channel.get("TITLE", "")
                self.bj_nick = channel.get("BJNICK", self.streamer_id)

                if not ch_domain or not ch_pt or not chat_no:
                    await self._emit_status("error", "채팅 서버 정보를 가져오지 못했습니다.")
                    await asyncio.sleep(10)
                    continue

                ws_url = f"wss://{ch_domain}:{ch_pt + 1}/Websocket/{self.streamer_id}"
                await self._connect_ws(ws_url, chat_no, ftk)

            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.exception("SOOP connector error")
                await self._emit_status("error", f"연결 오류: {exc} (10초 후 재시도)")
                await asyncio.sleep(10)

    async def _connect_ws(self, ws_url: str, chat_no: str, ftk: str) -> None:
        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE

        async with websockets.connect(
            ws_url,
            subprotocols=["chat"],
            ssl=ssl_ctx,
            ping_interval=None,
            max_size=2**20,
        ) as ws:
            # 1. Connect handshake
            await ws.send(build_packet(CMD_CONNECT, f"{SEP}{SEP}{SEP}16{SEP}"))
            await asyncio.sleep(0.2)
            # 2. Join chat room
            await ws.send(build_packet(CMD_JOIN, f"{SEP}{chat_no}{SEP}{ftk}{SEP}0{SEP}{SEP}"))

            await self._emit_status("connected", f"실시간 연결됨 ({self.bj_nick} - {self.channel_title})")
            print(f"[SOOP] 실시간 연결됨: {self.streamer_id} ({self.bj_nick})")

            ping_task = asyncio.create_task(self._ping_loop(ws))
            try:
                async for raw in ws:
                    if self._stop_event.is_set():
                        break
                    pkt = parse_packet(raw)
                    if not pkt:
                        continue
                    await self._handle_packet(pkt["cmd"], pkt["parts"])
            finally:
                ping_task.cancel()
                try:
                    await ping_task
                except asyncio.CancelledError:
                    pass

    async def _ping_loop(self, ws: Any) -> None:
        while not self._stop_event.is_set():
            await asyncio.sleep(50)
            await ws.send(build_packet(CMD_PING, SEP))

    async def _handle_packet(self, cmd: str, parts: list[str]) -> None:
        if cmd == CMD_BALLOON:
            # Typical parts: ['', bj_id, donor_id, donor_nick, count, ...]
            donor_id = parts[2] if len(parts) > 2 else ""
            donor_nick = parts[3] if len(parts) > 3 else "익명"
            try:
                count = int(parts[4]) if len(parts) > 4 else 0
            except ValueError:
                count = 0
            print(f"[SOOP 별풍선] {donor_nick}({donor_id}) -> {count}개 | raw={parts[:6]}")
            if count > 0:
                await self.on_balloon(donor_nick, donor_id, count, "SOOP 별풍선")

        elif cmd == CMD_ADBALLOON:
            donor_id = parts[2] if len(parts) > 2 else ""
            donor_nick = parts[3] if len(parts) > 3 else "익명"
            try:
                count = int(parts[4]) if len(parts) > 4 else 0
            except ValueError:
                count = 0
            print(f"[SOOP 애드벌룬] {donor_nick}({donor_id}) -> {count}개 | raw={parts[:6]}")
            if count > 0:
                await self.on_balloon(donor_nick, donor_id, count, "SOOP 애드벌룬")

        elif cmd == CMD_CHAT and self.on_chat:
            # Typical parts: ['', message, sender_id, ..., sender_nick, ...]
            message = parts[1] if len(parts) > 1 else ""
            sender_id = parts[2] if len(parts) > 2 else ""
            sender_nick = parts[6] if len(parts) > 6 else sender_id
            if message:
                await self.on_chat(sender_nick, sender_id, message)
