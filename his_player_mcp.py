# /// script
# requires-python = ">=3.10"
# dependencies = ["mcp==1.30.0", "httpx[socks]==0.29.0"]
# ///

"""通过标准输入输出，把 HIS 大厅的玩家操作提供给 MCP 客户端。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from contextlib import asynccontextmanager
from typing import Annotated, Any

import httpx
from pydantic import Field


DIRECTORY = "/api/his/play"
MCP_VERSION = "0.1.2"
COMPATIBLE_SKILL_VERSIONS = ("0.1.2",)
ROOM_ID = re.compile(r"lobby-[\w-]{1,120}", re.ASCII)
WAITING = {"waiting_for_start", "waiting_for_turn"}
JsonObject = dict[str, Any]
Version = Annotated[int, Field(ge=1)]
WaitSeconds = Annotated[int, Field(ge=0, le=20)]
Names = Annotated[list[str], Field(max_length=12)]


class PlayerError(ValueError):
    """可直接交给玩家的连接或操作错误。"""


def version_info(skill_version: str) -> JsonObject:
    """核对 HIS 对战玩家 Skill 与当前运行的 MCP 版本，无需连接大厅。"""
    return {
        "mcp_version": MCP_VERSION,
        "compatible_skill_versions": list(COMPATIBLE_SKILL_VERSIONS),
        "compatible": skill_version in COMPATIBLE_SKILL_VERSIONS,
    }


def _digest(value: Any) -> str:
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()[:24]


def _room_summary(lobby: JsonObject) -> JsonObject:
    return {
        **{key: lobby.get(key) for key in ("lobby_id", "name", "status", "ruleset", "hosting_mode")},
        "seats": [
            {key: seat.get(key) for key in ("faction", "controller", "display_name")}
            for seat in lobby.get("seats", [])
        ],
    }


def _action_details(snapshot: JsonObject, action_id: str) -> JsonObject:
    for action in snapshot["actions"]:
        if _digest(action) == action_id:
            return action
    raise PlayerError("该动作已不可用，请用 his_turn 刷新合法动作。")


def _negotiation_id(agreement: JsonObject) -> str:
    return (
        agreement.get("negotiation_id")
        or agreement.get("root_agreement_id")
        or (agreement.get("agreement_id") or "").split(":r", 1)[0]
    )


def _diplomacy(snapshot: JsonObject, negotiation_id: str) -> JsonObject | None:
    faction = snapshot.get("my_faction")
    if not faction or not negotiation_id:
        return None
    agreements = snapshot["game"]["state"].get("secret_diplomacy", [])
    fields = (
        "agreement_id", "revision", "round", "participants", "proposer", "receiver",
        "negotiation_kind", "status", "terms", "message", "responses",
    )
    versions = sorted(
        (
            {key: agreement[key] for key in fields if key in agreement}
            for agreement in agreements
            if faction in (agreement.get("participants") or [])
            and _negotiation_id(agreement) == negotiation_id
        ),
        key=lambda agreement: agreement.get("revision") or 1,
    )
    if not versions:
        return None
    return {"negotiation_id": negotiation_id, "current": versions[-1], "prior_revisions": versions[:-1]}


class HisPlayer:
    """用独立的普通玩家凭据接入现有 HIS 服务器房。"""

    def __init__(self, base_url: str, player_token: str, *, transport: httpx.AsyncBaseTransport | None = None):
        try:
            url = httpx.URL(base_url.strip())
        except httpx.InvalidURL:
            raise PlayerError("HIS_WORKBUDDY_BASE_URL 必须是有效的大厅服务地址。") from None
        if (url.scheme not in {"http", "https"} or not url.host or url.userinfo
                or url.query or url.fragment):
            raise PlayerError("HIS_WORKBUDDY_BASE_URL 需要 HTTP 或 HTTPS 服务地址，支持路径前缀。")
        if not player_token.strip():
            raise PlayerError("请在 MCP 的本地环境变量 HIS_WORKBUDDY_PLAYER_TOKEN 中设置独立玩家 Token。")
        self._http = httpx.AsyncClient(
            base_url=url, transport=transport, timeout=8, follow_redirects=False,
            trust_env=url.host not in {"localhost", "127.0.0.1", "::1"},
        )
        self._token = player_token.strip()
        self._login_lock = asyncio.Lock()
        self._session = 0
        self._metadata: JsonObject | None = None

    async def close(self) -> None:
        """关闭本地连接。"""
        await self._http.aclose()

    def _room_id(self, room: str) -> str:
        value = room.strip()
        if ROOM_ID.fullmatch(value):
            return value
        try:
            link = httpx.URL(value)
        except httpx.InvalidURL:
            raise PlayerError("请提供 HIS 房间分享链接或房间 ID。") from None
        player_url = self._http.base_url.join("his/play")
        rooms = link.params.get_list("room")
        if (link.userinfo or (link.scheme, link.host, link.port) !=
                (player_url.scheme, player_url.host, player_url.port)
                or link.path.rstrip("/") != player_url.path or len(rooms) != 1
                or not ROOM_ID.fullmatch(rooms[0])):
            raise PlayerError("请提供当前配置大厅的 HIS 房间分享链接或房间 ID。")
        return rooms[0]

    async def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            return await self._http.request(method, path, **kwargs)
        except httpx.RequestError:
            raise PlayerError("HIS 服务未返回结果，请用 his_turn 核对当前盘面后重试。") from None

    @staticmethod
    def _json(response: httpx.Response) -> JsonObject:
        try:
            body = response.json()
        except ValueError:
            body = {}
        if not response.is_success:
            detail = body.get("detail") if isinstance(body, dict) else None
            message = detail.get("message") if isinstance(detail, dict) else detail
            raise PlayerError(message if isinstance(message, str) else f"HIS 请求失败（HTTP {response.status_code}）。")
        if not isinstance(body, dict) or not body:
            raise PlayerError("HIS 返回了无法读取的响应，请检查大厅地址或服务版本。")
        return body

    async def _login(self, previous: int) -> None:
        async with self._login_lock:
            if self._session != previous:
                return
            self._http.cookies.clear()
            response = await self._send("POST", f"{DIRECTORY}/auth/exchange", json={"token": self._token})
            identity = self._json(response).get("identity") or {}
            if identity.get("identity_type") != "player" or not identity.get("can_play"):
                self._http.cookies.clear()
                raise PlayerError("请给对战助手配置一个具备对战权限的普通 HIS 玩家 Token。")
            self._session += 1

    async def _request(self, method: str, path: str, **kwargs: Any) -> JsonObject:
        if self._session == 0:
            await self._login(0)
        session = self._session
        response = await self._send(method, path, **kwargs)
        if response.status_code == 401:
            await self._login(session)
            response = await self._send(method, path, **kwargs)
        return self._json(response)

    @staticmethod
    def _path(room_id: str) -> str:
        return f"/server{DIRECTORY}/lobbies/{room_id}"

    async def list_rooms(self) -> JsonObject:
        """列出可见的 HIS 服务器房、势力席位以及当前是否开局。"""
        result = await self._request("GET", f"{DIRECTORY}/lobbies")
        return {"rooms": [_room_summary(room) for room in result["lobbies"] if room.get("hosting_mode") == "server"]}

    async def join(self, room: str, faction: str | None = None) -> JsonObject:
        """用房间分享链接或 ID 加入服务器房。提供大厅返回的势力 ID 时预占该席。"""
        room_id = self._room_id(room)
        directory_path = f"{DIRECTORY}/lobbies/{room_id}"
        result = await self._request("POST", f"{directory_path}/join", json={})
        lobby = result["lobby"]
        if lobby.get("hosting_mode") != "server":
            raise PlayerError("这个房间由浏览器房主运行。请选一个服务器房使用 HIS 对战助手。")
        own_faction = result.get("my_faction")
        if faction and own_faction != faction:
            result = await self._request("POST", f"{self._path(room_id)}/claim", json={"faction": faction})
            lobby, own_faction = result["lobby"], faction
        return {"room": _room_summary(lobby), "my_faction": own_faction}

    async def _game(self, room_id: str) -> JsonObject:
        return await self._request("GET", f"{self._path(room_id)}/game")

    async def _turn_view(self, room_id: str) -> JsonObject:
        snapshot = await self._game(room_id)
        lobby = snapshot["lobby"]
        game = snapshot.get("game") or {}
        state = game.get("state", {})
        runtime = snapshot.get("runtime") or {}
        faction = snapshot.get("my_faction")
        room_status = lobby["status"]
        seat = next((seat for seat in lobby["seats"] if seat["faction"] == faction), {})
        if room_status in {"finished", "closed", "paused"}:
            status = room_status
        elif runtime.get("status") == "failed":
            status = "failed"
        elif not game:
            # /game 在开局前使用公开视图，目录成员接口仍能识别已经选好的席位。
            member = await self._request("GET", f"{DIRECTORY}/lobbies/{room_id}")
            faction = member.get("my_faction")
            status = "waiting_for_start" if faction else "seat_required"
        elif not faction:
            status = "seat_required"
        elif seat.get("temporary_ai"):
            status = "delegated"
        elif snapshot["actions"]:
            status = "ready"
        else:
            status = "waiting_for_turn"

        view = {
            "status": status, "room_id": room_id, "my_faction": faction, "version": game.get("version"),
            "round": state.get("round"), "phase": state.get("phase"), "impulse": state.get("impulse"),
            "active_faction": state.get("active_faction"), "responsible_faction": runtime.get("responsible_faction"),
            "actions": [{"action_id": _digest(action), "type": action["type"], "title": action["title"]}
                        for action in snapshot["actions"]] if status == "ready" else [],
        }
        if status == "ready":
            factions = state.get("factions", {})
            own = factions.get(faction, {})
            view.update(
                scores={name: row.get("total_vp") for name, row in factions.items()},
                hand=own.get("hand", []), home_cards=own.get("home_cards", []), cp_remaining=own.get("cp_remaining"),
                diplomatic_hand=state.get("diplomatic_cards", {}).get("hand_details", []),
                deadline_at=runtime.get("deadline_at") or seat.get("deadline_at"),
            )
        if status == "finished":
            view["winner"] = state.get("winner")
        return view

    async def _watch(self, room_id: str) -> JsonObject:
        # 复用网页的 SSE 更新信号，只在状态变动后重新读取这个席位的玩家投影。
        try:
            async with self._http.stream("GET", f"{self._path(room_id)}/stream", timeout=None) as response:
                if not response.is_success:
                    await response.aread()
                    self._json(response)
                async for line in response.aiter_lines():
                    if line == "event: state":
                        view = await self._turn_view(room_id)
                        if view["status"] not in WAITING:
                            return view
                    elif line in {"event: access_revoked", "event: terminated", "event: closed"}:
                        return {"status": line.split(": ", 1)[1], "room_id": room_id, "actions": []}
        except httpx.RequestError:
            raise PlayerError("HIS 房间更新流中断，请刷新当前回合。") from None
        return await self._turn_view(room_id)

    async def turn(self, room: str, wait_seconds: WaitSeconds = 15) -> JsonObject:
        """读取本席位的待执行动作。等待时监听房间更新，至多等待指定秒数。"""
        room_id = self._room_id(room)
        view = await self._turn_view(room_id)
        if wait_seconds and view["status"] in WAITING:
            try:
                return await asyncio.wait_for(self._watch(room_id), timeout=wait_seconds)
            except asyncio.TimeoutError:
                return await self._turn_view(room_id)
        return view

    async def _at_version(self, room_id: str, expected_version: int) -> JsonObject:
        snapshot = await self._game(room_id)
        if (snapshot.get("game") or {}).get("version") != expected_version:
            raise PlayerError("盘面版本已变化，请重新调用 his_turn 获取当前候选。")
        return snapshot

    async def describe_action(self, room: str, expected_version: Version, action_id: str) -> JsonObject:
        """读当前合法动作的参数和约束。外交响应还提供本席可见的条款、附言和协商历史。"""
        snapshot = await self._at_version(self._room_id(room), expected_version)
        action = _action_details(snapshot, action_id)
        if action["type"] != "resolve_decision":
            return action
        properties = action.get("payload_schema", {}).get("properties", {})
        rules = properties.get("response", {}).get("x-negotiation-rules") or {}
        negotiation_id = _negotiation_id(rules)
        decision_id = properties.get("decision_id", {}).get("const", "")
        if not negotiation_id and decision_id.startswith("diplomacy-"):
            # 旧存档的优先依据仍是引擎生成的响应编号。
            agreement_id = decision_id.removeprefix("diplomacy-").removesuffix("-final")
            negotiation_id = _negotiation_id({"agreement_id": agreement_id})
        diplomacy = _diplomacy(snapshot, negotiation_id)
        return {**action, "diplomacy": diplomacy} if diplomacy is not None else action

    async def inspect(
        self, room: str, expected_version: Version, spaces: Names | None = None, card_ids: Names | None = None,
        negotiation_id: str | None = None,
    ) -> JsonObject:
        """查询地图地点、公开牌面或本席参加的外交交涉。交涉编号取自提案或动作详情。"""
        snapshot = await self._at_version(self._room_id(room), expected_version)
        state = snapshot["game"]["state"]
        board = state.get("spaces", {})
        result: JsonObject = {"version": expected_version}
        if negotiation_id is not None:
            diplomacy = _diplomacy(snapshot, negotiation_id)
            if diplomacy is None:
                raise PlayerError("未找到本席可查看的外交交涉，请核对交涉编号。")
            result["diplomacy"] = diplomacy
        if spaces:
            result["spaces"] = {name: board.get(name) for name in spaces}
        if card_ids:
            if self._metadata is None:
                self._metadata = await self._request("GET", "/api/his/ui/metadata")
            cards = dict(self._metadata.get("cards", {}))
            for home_cards in self._metadata.get("home_cards", {}).values():
                for card in home_cards:
                    cards[card["name"]] = cards[card["id"]] = card
            references = state.get("card_reference", {})
            result["cards"] = {
                card_id: ({**cards.get(card_id, {}), **references.get(card_id, {})} or None) for card_id in card_ids
            }
        return result

    async def submit(self, room: str, expected_version: Version, action_id: str, payload: JsonObject) -> JsonObject:
        """为当前席位提交一个合法动作。payload 必须符合 his_describe_action 返回的参数定义。"""
        room_id = self._room_id(room)
        snapshot = await self._at_version(room_id, expected_version)
        action = _action_details(snapshot, action_id)
        command = {"expected_version": expected_version, "type": action["type"], "payload": payload}
        command["command_id"] = "mcp-" + _digest([room_id, snapshot["my_faction"], action_id, command])
        result = await self._request("POST", f"{self._path(room_id)}/commands", json=command)
        return {
            "accepted": result["accepted"], "version": result["version"], "command_id": result["command_id"],
            "idempotent_replay": result.get("idempotent_replay", False), "error": result.get("error"),
            "events": [event["type"] for event in result.get("events", [])],
        }


def create_server(player: HisPlayer):
    """以 stdio 方式注册普通玩家能力。"""
    from mcp.server.fastmcp import FastMCP
    from mcp.types import ToolAnnotations

    @asynccontextmanager
    async def lifespan(_server):
        try:
            yield None
        finally:
            await player.close()

    server = FastMCP("HIS 对战玩家", lifespan=lifespan)
    read_only = ToolAnnotations(readOnlyHint=True)
    server.add_tool(version_info, name="his_version", annotations=read_only)
    server.add_tool(player.list_rooms, name="his_list_rooms", annotations=read_only)
    server.add_tool(player.join, name="his_join", annotations=ToolAnnotations(destructiveHint=False))
    server.add_tool(player.turn, name="his_turn", annotations=read_only)
    server.add_tool(player.describe_action, name="his_describe_action", annotations=read_only)
    server.add_tool(player.inspect, name="his_inspect", annotations=read_only)
    server.add_tool(player.submit, name="his_submit")
    return server


if __name__ == "__main__":
    try:
        player = HisPlayer(os.getenv("HIS_WORKBUDDY_BASE_URL", ""), os.getenv("HIS_WORKBUDDY_PLAYER_TOKEN", ""))
    except PlayerError as exc:
        raise SystemExit(str(exc)) from None
    create_server(player).run(transport="stdio")
