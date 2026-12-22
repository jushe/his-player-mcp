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
import secrets
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Annotated, Any

import httpx
from pydantic import Field
from pydantic_core import to_json


DIRECTORY = "/api/his/play"
MCP_VERSION = "0.3.1"
COMPATIBLE_SKILL_VERSIONS = ("0.3.1",)
TURN_LIMIT = 2_000
REVIEW_LIMIT = 6_000
TERM_LIMIT = 8_000
RESULT_LIMIT = 15_000
ROOM_ID = re.compile(r"lobby-[\w-]{1,120}", re.ASCII)
WAITING = {"waiting_for_start", "waiting_for_turn"}
DISCOVERIES = ("st_lawrence", "great_lakes", "mississippi", "amazon")
EMPIRES = ("maya", "aztec", "inca")
VOYAGE_EVENTS = {"4": "explore", "83": "explore", "58": "conquer"}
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


def _world_action(action: JsonObject) -> bool:
    schema = action.get("payload_schema") or {}
    if action["type"] == "new_world_action" or "x-new-world-exploration-choice-facts" in schema:
        return True
    if action["type"] != "play_card":
        return False
    cards = schema.get("properties", {}).get("card_id", {})
    return any(card in VOYAGE_EVENTS for card in cards.get("enum", [cards.get("const")]))


def _remaining(world: JsonObject) -> JsonObject:
    """只根据已结算的公开成果列出目标。缺少整项投影时保留未知。"""
    discoveries, conquered = world.get("discoveries"), world.get("conquered")
    explore = conquer = None
    if isinstance(discoveries, dict) and "circumnavigation" in world:
        explore = [site for site in DISCOVERIES if site not in discoveries]
        # 太平洋海峡是首次尝试环球航行的奖励，不能独立选择。
        if world["circumnavigation"] is None:
            explore.append("circumnavigation")
    if isinstance(conquered, dict):
        # 枯竭只影响后续收益，不释放帝国。
        conquer = [site for site in EMPIRES if site not in conquered]
    return {"explore": explore, "conquer": conquer}


def _world_view(world: JsonObject) -> JsonObject:
    """仅投影公开归属、殖民地和待结算航程，不复制历史或人物池。"""
    def claim(row: JsonObject) -> JsonObject:
        return {key: row[key] for key in ("name", "faction", "round", "vp", "status") if key in row}

    view: JsonObject = {"remaining": _remaining(world)}
    for key in ("discoveries", "conquered"):
        if isinstance(world.get(key), dict):
            view[key] = {site: claim(row) for site, row in world[key].items()}
    if "circumnavigation" in world:
        globe = world["circumnavigation"]
        view["circumnavigation"] = claim(globe) if globe is not None else None
    if isinstance(world.get("colonies"), dict):
        view["colonies"] = {
            owner: [claim(row) for row in rows if row.get("status") in ("underway", "established")]
            for owner, rows in world["colonies"].items()
        }
    pending = {}
    in_progress = {"underway", "assigned", "resolving", "awaiting_choice"}
    for kind, field in (("explore", "explorations"), ("conquer", "conquests")):
        if not isinstance(world.get(field), dict):
            continue
        pending[kind] = {}
        for owner, rows in world[field].items():
            count = sum(row.get("status") in in_progress for row in rows)
            if count:
                pending[kind][owner] = count
    if pending:
        view["pending"] = pending
    return view


def _check_voyage(action: JsonObject, payload: JsonObject, state: JsonObject) -> None:
    """只检查新发起的航程，不干预殖民、卡牌换 CP 或已经开始的结算。"""
    if action["type"] == "new_world_action":
        kind = str(payload.get("action", "")).strip()
    elif action["type"] == "play_card" and payload.get("mode", "event") == "event":
        kind = VOYAGE_EVENTS.get(str(payload.get("card_id", "")).strip())
    else:
        return
    if kind in ("explore", "conquer") and _remaining(state.get("new_world") or {})[kind] == []:
        label = "探索" if kind == "explore" else "征服"
        raise PlayerError(f"新大陆已无{label}目标，MCP 未提交本次航行。请改选其他行动或将牌用作 CP。")


def _negotiation_id(agreement: JsonObject) -> str:
    return (
        agreement.get("negotiation_id")
        or agreement.get("root_agreement_id")
        or (agreement.get("agreement_id") or "").split(":r", 1)[0]
    )


def _diplomacy(snapshot: JsonObject, negotiation_id: str, revision: int | None = None) -> JsonObject | None:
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
    if revision is not None:
        selected = next((v for v in versions if (v.get("revision") or 1) == revision), None)
        if selected is None:
            raise PlayerError("本席没有该版交涉记录。")
        return {"negotiation_id": negotiation_id, "selected": selected}
    return {"negotiation_id": negotiation_id, "current": versions[-1], "prior_revision_count": len(versions) - 1}


def _term_branches(action: JsonObject) -> dict[str, JsonObject]:
    properties = action.get("payload_schema", {}).get("properties", {})
    if action["type"] == "resolve_decision":
        response = properties.get("response", {})
        rules = response.get("x-negotiation-rules", {})
        if rules.get("final_confirmation") or rules.get("may_counter") is False:
            return {}
        properties = next((v["properties"] for v in response.get("oneOf", [])
                           if v.get("properties", {}).get("option", {}).get("const") == "counter"), {})
    elif action["type"] not in {"propose_diplomatic_agreement", "make_peace"}:
        return {}
    branches = properties.get("terms", {}).get("items", {}).get("oneOf", [])
    return {v["properties"]["type"]["const"]: v for v in branches
            if v.get("properties", {}).get("type", {}).get("const")}


def _review_schema(schema: Any, types: list[str]) -> Any:
    """生成阅读用副本。原始动作仍用于计算 action_id 和提交前复核。"""
    if isinstance(schema, list):
        return [_review_schema(item, types) for item in schema]
    if not isinstance(schema, dict):
        return schema
    result = {}
    for key, value in schema.items():
        if key in {"x-current-diplomatic-options", "x-current-round-proposal-history", "x-term-facts"}:
            continue
        if key == "terms" and isinstance(value, dict) and "oneOf" in value.get("items", {}):
            result[key] = {**value, "items": {
                "type": "object", "required": ["type"], "properties": {"type": {"enum": types}},
                "x-details-tool": "his_diplomatic_term",
            }}
        else:
            result[key] = _review_schema(value, types)
    return result


def _term_schema(value: Any, board: dict[str, Any]) -> Any:
    """旧大厅在多个字段中重复整个地图。只合并与地图完全一致的枚举。"""
    if isinstance(value, list):
        return [_term_schema(item, board) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        if (key == "enum" and board and isinstance(item, list) and len(item) == len(board)
                and all(isinstance(name, str) for name in item) and set(item) == board.keys()):
            result["x-location-source"] = "state.spaces"
        else:
            result[key] = _term_schema(item, board)
    return result


def _territories(options: JsonObject, sources: set[str], space: str | None,
                 target: str | None) -> JsonObject:
    """只传地点和接收方。用相同接收方分组，保留次要势力归还选项。"""
    groups: dict[tuple[str, tuple[str, ...]], list[str]] = {}
    values = options.get("territory_transfer_options_by_controller") or {}
    fallback = options.get("transferable_spaces_by_faction") or {}
    result: JsonObject = {}
    for owner in sorted(values.keys() | fallback.keys()):
        if sources and owner not in sources:
            continue
        rows = values.get(owner) or fallback.get(owner, [])
        entries = rows.items() if isinstance(rows, dict) else ((None, row) for row in rows)
        for key, row in entries:
            data = row if isinstance(row, dict) else {}
            name = row if isinstance(row, str) else data.get("space") or data.get("name") or key
            allowed = data.get("allowed_targets") or data.get("targets") or data.get("recipient_factions") or []
            if not name or (space and name != space) or (target and allowed and target not in allowed):
                continue
            groups.setdefault((owner, tuple(allowed)), []).append(name)
            if space and target and target in allowed:
                # 旧大厅已提供逐目标数据，只取请求的那一个。
                preview = data.get("dynamic_control_value_if_transferred_by_target", {}).get(target)
                if preview:
                    result["preview"] = preview
    result["territories"] = [
        {"from": owner, "allowed_targets": list(allowed), "spaces": names}
        for (owner, allowed), names in groups.items()
    ]
    return result


def _term_candidates(snapshot: JsonObject, action: JsonObject, term_type: str, source: str | None,
                     target: str | None, space: str | None) -> JsonObject:
    schema = action["payload_schema"]
    options = schema.get("x-current-diplomatic-options", {})
    response = schema.get("properties", {}).get("response", {})
    parties = set(response.get("x-negotiation-rules", {}).get("participants") or [])
    if source and parties and source not in parties:
        raise PlayerError("请从本次交涉的参与方中选择提供方。")
    sources = {source} if source else parties

    def select(data: JsonObject, owners: set[str]) -> JsonObject:
        return {key: value for key, value in data.items() if not owners or key in owners}

    if term_type == "transfer_space":
        result = _territories(options, sources, space, target)
        preview = snapshot.get("diplomatic_transfer_preview") or {}
        if (space and target and preview.get("space") == space and preview.get("controller_after") == target
                and any(row["from"] == preview.get("controller_before") and target in row["allowed_targets"]
                        for row in result["territories"])):
            result["preview"] = preview
        return result
    if term_type == "transfer_mercenaries":
        trade = options.get("mercenary_trade", {})
        return {"source_spaces_by_faction": select(trade.get("source_spaces_by_faction", {}), sources),
                "recipient_destinations_by_faction": select(
                    trade.get("recipient_destinations_by_faction", {}), {target} if target else parties)}
    if term_type == "return_leader":
        return {"captured_leaders_by_captor": select(options.get("captured_leaders_by_captor", {}), sources)}
    if term_type == "loan_fleets":
        loan = options.get("fleet_loan", {})
        result = {key: select(loan[key], sources) for key in (
            "inventory_by_owner_by_faction", "controlled_fleets_by_faction", "loanable_naval_leaders_by_faction"
        ) if key in loan}
        if "borrower_selects_destination_after_acceptance" in loan:
            result["borrower_selects_destination_after_acceptance"] = loan["borrower_selects_destination_after_acceptance"]
        return result
    return {}


def _size(result: JsonObject) -> int:
    # FastMCP 将结构化结果再以缩进 JSON 写入 TextContent。
    return len(to_json(result, indent=2).decode("utf-8"))


@dataclass(frozen=True)
class _PageSet:
    expires: float
    room_id: str | None
    version: int | None
    faction: str | None
    action_id: str | None
    limit: int
    summary: JsonObject
    data: str | list[JsonObject]


class HisPlayer:
    """用独立的普通玩家凭据接入现有 HIS 服务器房。"""

    def __init__(self, base_url: str, player_token: str, *, transport: httpx.AsyncBaseTransport | None = None):
        try:
            url = httpx.URL(base_url.strip())
        except httpx.InvalidURL:
            raise PlayerError("HIS_MCP_BASE_URL 必须是有效的大厅服务地址。") from None
        if (url.scheme not in {"http", "https"} or not url.host or url.userinfo
                or url.query or url.fragment):
            raise PlayerError("HIS_MCP_BASE_URL 需要 HTTP 或 HTTPS 服务地址，支持路径前缀。")
        if not player_token.strip():
            raise PlayerError("请在 MCP 的本地环境变量 HIS_MCP_PLAYER_TOKEN 中设置独立玩家 Token。")
        self._http = httpx.AsyncClient(
            base_url=url, transport=transport, timeout=8, follow_redirects=False,
            trust_env=url.host not in {"localhost", "127.0.0.1", "::1"},
        )
        self._token = player_token.strip()
        self._login_lock = asyncio.Lock()
        self._session = 0
        self._metadata: JsonObject | None = None
        self._pages: OrderedDict[str, _PageSet] = OrderedDict()

    async def close(self) -> None:
        """关闭本地连接。"""
        self._pages.clear()
        await self._http.aclose()

    def _bounded(self, result: JsonObject, limit: int = RESULT_LIMIT, *,
                 room_id: str | None = None, snapshot: JsonObject | None = None,
                 action_id: str | None = None) -> JsonObject:
        if _size(result) <= limit:
            return result
        # 仅在当前玩家进程短暂保存超限回执。读下一页不再提交命令或重新加入房间。
        now = time.monotonic()
        while self._pages and (len(self._pages) >= 8 or next(iter(self._pages.values())).expires <= now):
            self._pages.popitem(last=False)
        key = secrets.token_urlsafe(18)
        snapshot = snapshot or {}
        version = (snapshot.get("game") or {}).get("version")
        summary = {k: result[k] for k in ("status", "version", "my_faction", "accepted", "command_id", "idempotent_replay")
                   if k in result and len(str(result[k])) < 120}
        if action_id:
            summary["action_id"] = action_id
        # 候选清单尽量按完整动作分页。单条超长文本以可拼回原值的 JSON 片段传输。
        actions = result.get("actions")
        base = {**result, "actions": []}
        if (actions and _size(base) < limit - 300
                and all(_size({**base, "actions": [item]}) < limit - 200 for item in actions)):
            summary, data = base, actions
        else:
            data = to_json(result).decode("utf-8")
        self._pages[key] = _PageSet(now + 300, room_id, version, snapshot.get("my_faction"),
                                    action_id, limit, summary, data)
        return self._page(key, 0)

    def _page(self, key: str, offset: int) -> JsonObject:
        entry = self._pages[key]
        data, limit = entry.data, entry.limit
        if offset < 0 or offset >= len(data):
            raise PlayerError("分页位置无效。")
        field = "actions" if isinstance(data, list) else "json_fragment"

        def part(end: int) -> JsonObject:
            return {**entry.summary, "partial": True, "offset": offset, field: data[offset:end],
                    "next_cursor": f"{key}.{end}" if end < len(data) else None}

        low, high = offset, min(offset + limit, len(data))
        while low < high:
            middle = (low + high + 1) // 2
            if _size(part(middle)) <= limit:
                low = middle
            else:
                high = middle - 1
        if low == offset:
            raise PlayerError("单条记录超出分页限制，请缩小查询范围。")
        return part(low)

    async def read_page(self, cursor: str) -> JsonObject:
        """只读下一页。按顺序合并 actions，或拼接 json_fragment 后解析，再依据完整内容行动。"""
        key, _, position = cursor.partition(".")
        entry = self._pages.get(key)
        if not entry or entry.expires <= time.monotonic():
            self._pages.pop(key, None)
            raise PlayerError("分页已失效，请刷新只读信息，勿重复提交命令。")
        if not re.fullmatch(r"[0-9]{1,12}", position):
            raise PlayerError("分页位置无效。")
        if entry.room_id and entry.version is not None:
            snapshot = await self._at_version(entry.room_id, entry.version)
            if snapshot.get("my_faction") != entry.faction:
                raise PlayerError("当前席位已变化，请刷新。")
            if entry.action_id:
                _action_details(snapshot, entry.action_id)
        if self._pages.get(key) is not entry or entry.expires <= time.monotonic():
            raise PlayerError("分页已失效，请刷新只读信息。")
        return self._page(key, int(position))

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
            if isinstance(message, str) and len(message) > 1000:
                message = message[:1000] + "…（错误详情过长，请刷新当前动作。）"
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
        return self._bounded({"rooms": [_room_summary(room) for room in result["lobbies"]
                                        if room.get("hosting_mode") == "server"]})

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
        return self._bounded({"room": _room_summary(lobby), "my_faction": own_faction})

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
            if any(_world_action(action) for action in snapshot["actions"]):
                view["new_world"] = {"remaining": _remaining(state.get("new_world") or {})}
        if status == "finished":
            view["winner"] = state.get("winner")
        return self._bounded(view, TURN_LIMIT, room_id=room_id, snapshot=snapshot)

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
        """读取本席位的待执行动作及相关新大陆目标。等待时监听房间更新。"""
        room_id = self._room_id(room)
        view = await self._turn_view(room_id)
        if wait_seconds and view["status"] in WAITING:
            try:
                return await asyncio.wait_for(self._watch(room_id), timeout=wait_seconds)
            except asyncio.TimeoutError:
                return await self._turn_view(room_id)
        return view

    async def _at_version(self, room_id: str, expected_version: int, *,
                          preview: dict[str, str] | None = None) -> JsonObject:
        snapshot = (await self._request("GET", f"{self._path(room_id)}/game", params=preview)
                    if preview else await self._game(room_id))
        if (snapshot.get("game") or {}).get("version") != expected_version:
            raise PlayerError("盘面版本已变化，请重新调用 his_turn 获取当前候选。")
        return snapshot

    async def describe_action(self, room: str, expected_version: Version, action_id: str) -> JsonObject:
        """读动作约束。航行前核对 new_world.remaining，空列表表示该类无目标。外交起草用 his_diplomatic_term。"""
        room_id = self._room_id(room)
        snapshot = await self._at_version(room_id, expected_version)
        action = _action_details(snapshot, action_id)
        if _world_action(action):
            action = {**action, "new_world": _world_view(snapshot["game"]["state"].get("new_world") or {})}
        properties = action.get("payload_schema", {}).get("properties", {})
        rules = properties.get("response", {}).get("x-negotiation-rules") or {}
        negotiation_id = _negotiation_id(rules)
        decision_id = properties.get("decision_id", {}).get("const", "")
        if not negotiation_id and isinstance(decision_id, str) and decision_id.startswith("diplomacy-"):
            # 旧存档的优先依据仍是引擎生成的响应编号。
            agreement_id = decision_id.removeprefix("diplomacy-").removesuffix("-final")
            negotiation_id = _negotiation_id({"agreement_id": agreement_id})
        limit = RESULT_LIMIT
        if (action["type"] in {"propose_diplomatic_agreement", "make_peace"}
                or (action["type"] == "resolve_decision" and (rules or negotiation_id))):
            limit = REVIEW_LIMIT
            types = list(_term_branches(action))
            action = {**action, "payload_schema": _review_schema(action["payload_schema"], types),
                      "term_types": types}
            diplomacy = _diplomacy(snapshot, negotiation_id)
            if diplomacy is not None:
                action["diplomacy"] = diplomacy
        return self._bounded(action, limit, room_id=room_id, snapshot=snapshot, action_id=action_id)

    async def diplomatic_term(
        self, room: str, expected_version: Version, action_id: str, term_type: str,
        source: str | None = None, target: str | None = None, space: str | None = None,
    ) -> JsonObject:
        """取一个可提条款的字段与候选。source 为提供方，target 为接收方。指定转让地点及接收方可预览收益。"""
        room_id = self._room_id(room)
        preview = ({"transfer_space": space, "transfer_target": target}
                   if term_type == "transfer_space" and space and target else None)
        snapshot = await self._at_version(room_id, expected_version, preview=preview)
        action = _action_details(snapshot, action_id)
        branch = _term_branches(action).get(term_type)
        if branch is None:
            raise PlayerError("当前动作不允许提出该条款，请核对 his_describe_action 的 term_types。")
        board = snapshot["game"]["state"].get("spaces", {})
        result = {
            "version": expected_version, "action_id": action_id, "term_type": term_type,
            "schema": _term_schema(branch, board),
            "candidates": _term_candidates(snapshot, action, term_type, source, target, space),
        }
        return self._bounded(result, TERM_LIMIT, room_id=room_id, snapshot=snapshot, action_id=action_id)

    async def inspect(
        self, room: str, expected_version: Version, spaces: Names | None = None, card_ids: Names | None = None,
        negotiation_id: str | None = None, revision: Version | None = None, new_world: bool = False,
    ) -> JsonObject:
        """查询地点、牌面、本席交涉或新大陆。new_world=true 返回归属和剩余目标，空列表表示已满，null 表示未知。"""
        if revision is not None and not negotiation_id:
            raise PlayerError("查询历史版本需要交涉编号。")
        room_id = self._room_id(room)
        snapshot = await self._at_version(room_id, expected_version)
        state = snapshot["game"]["state"]
        board = state.get("spaces", {})
        result: JsonObject = {"version": expected_version}
        if new_world:
            result["new_world"] = _world_view(state.get("new_world") or {})
        if negotiation_id is not None:
            diplomacy = _diplomacy(snapshot, negotiation_id, revision)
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
        return self._bounded(result, REVIEW_LIMIT if negotiation_id else RESULT_LIMIT,
                             room_id=room_id, snapshot=snapshot)

    async def submit(self, room: str, expected_version: Version, action_id: str, payload: JsonObject) -> JsonObject:
        """按 his_describe_action 的参数提交当前动作。MCP 会拦截已无目标的探索或征服。"""
        room_id = self._room_id(room)
        snapshot = await self._at_version(room_id, expected_version)
        action = _action_details(snapshot, action_id)
        _check_voyage(action, payload, snapshot["game"]["state"])
        command = {"expected_version": expected_version, "type": action["type"], "payload": payload}
        command["command_id"] = "mcp-" + _digest([room_id, snapshot["my_faction"], action_id, command])
        result = await self._request("POST", f"{self._path(room_id)}/commands", json=command)
        return self._bounded({
            "accepted": result["accepted"], "version": result["version"], "command_id": result["command_id"],
            "idempotent_replay": result.get("idempotent_replay", False), "error": result.get("error"),
            "events": [event["type"] for event in result.get("events", [])],
        })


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
    server.add_tool(player.diplomatic_term, name="his_diplomatic_term", annotations=read_only)
    server.add_tool(player.read_page, name="his_read_page", annotations=read_only)
    server.add_tool(player.inspect, name="his_inspect", annotations=read_only)
    server.add_tool(player.submit, name="his_submit")
    return server


if __name__ == "__main__":
    try:
        player = HisPlayer(os.getenv("HIS_MCP_BASE_URL", ""), os.getenv("HIS_MCP_PLAYER_TOKEN", ""))
    except PlayerError as exc:
        raise SystemExit(str(exc)) from None
    create_server(player).run(transport="stdio")
