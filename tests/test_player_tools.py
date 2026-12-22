"""合成的玩家响应。全程使用内存传输，不连接大厅。"""

import copy
import json
import unittest
from unittest.mock import patch

import httpx

from his_player_mcp import HisPlayer, PlayerError, _digest, _size, create_server, version_info


ROOM = "lobby-example"
PARTIES = ["france", "england"]
LAND = {"type": "transfer_space", "from": "france", "to": "england", "space": "甲城"}


def snapshot():
    locations = ["甲城"] + [f"地点{i}" for i in range(150)]
    terms = {"type": "array", "minItems": 1, "items": {"oneOf": [
        {"type": "object", "required": ["type", "from", "to", "space"], "properties": {
            "type": {"const": "transfer_space"}, "space": {"type": "string", "enum": locations},
            "from": {"enum": PARTIES}, "to": {"enum": PARTIES},
        }},
        *[{"type": "object", "properties": {"type": {"const": name}}} for name in
          ("loan_fleets", "transfer_mercenaries", "return_leader", "random_cards")],
    ]}}
    response = {
        "x-negotiation-rules": {"negotiation_id": "example", "participants": PARTIES, "may_counter": True},
        "oneOf": [
            {"properties": {"option": {"const": option}}, "required": ["option"]}
            for option in ("accept", "reject")
        ] + [{"properties": {"option": {"const": "counter"}, "terms": terms}, "required": ["option", "terms"]}],
    }
    options = {
        "territory_transfer_options_by_controller": {
            "france": [{"space": loc, "allowed_targets": ["england", "scotland"],
                        "dynamic_control_value_if_transferred_by_target": {
                            "england": {"space": loc, "estimate": 1}, "scotland": {"long": "值" * 1700}}}
                       for loc in locations],
            "papacy": [{"space": "丙城", "allowed_targets": ["france"]}],
        },
        "mercenary_trade": {"source_spaces_by_faction": {"france": {"甲城": 2}},
                            "recipient_destinations_by_faction": {"england": ["乙城"]}},
        "fleet_loan": {"inventory_by_owner_by_faction": {"france": {"scotland": {"fleets": {"甲港": 1}}}}},
        "captured_leaders_by_captor": {"england": ["示例将领"]},
    }
    action = {"type": "resolve_decision", "title": "回复提案", "payload_schema": {
        "required": ["decision_id", "response"], "properties": {
            "decision_id": {"const": "diplomacy-example:r2"}, "response": response,
        }, "x-current-diplomatic-options": options,
    }}
    history = [
        {"negotiation_id": "example", "participants": PARTIES, "revision": 1, "message": "旧附言" * 4000},
        {"negotiation_id": "example", "participants": PARTIES, "revision": 2,
         "message": "新附言", "terms": [LAND]},
        {"negotiation_id": "hidden", "participants": ["papacy", "england"], "message": "不可见"},
    ]
    return {
        "my_faction": "france", "lobby": {"status": "active", "seats": [{"faction": "france"}]},
        "game": {"version": 5, "state": {"secret_diplomacy": history, "spaces": {k: {} for k in locations}}},
        "actions": [action],
    }


class PlayerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.data = snapshot()
        self.action = self.data["actions"][0]
        self.schema = self.action["payload_schema"]
        self.props = self.schema["properties"]
        self.options = self.schema["x-current-diplomatic-options"]
        self.commands = []
        self.query = None

        def respond(request):
            if request.method == "POST" and request.url.path.endswith("/auth/exchange"):
                return httpx.Response(200, json={"identity": {"identity_type": "player", "can_play": True}})
            if request.method == "GET" and request.url.path.endswith("/game"):
                self.query = dict(request.url.params)
                return httpx.Response(200, json=self.data)
            self.assertEqual(request.method, "POST")
            self.assertTrue(request.url.path.endswith("/commands"))
            command = json.loads(request.content)
            self.commands.append(command)
            return httpx.Response(200, json={"accepted": True, "command_id": command["command_id"],
                                            "version": 6, "events": [{"type": "事件"}] * 2000})

        self.player = HisPlayer("https://example.invalid", "synthetic", transport=httpx.MockTransport(respond))
        self.addAsyncCleanup(self.player.close)
        self.server = create_server(self.player)

    def args(self):
        return {"room": ROOM, "expected_version": 5, "action_id": _digest(self.action)}

    async def call(self, tool, limit=15_000, **arguments):
        content, structured = await self.server.call_tool("his_" + tool, arguments)
        self.assertEqual(len(content), 1)
        self.assertLessEqual(len(content[0].text), limit)
        self.assertEqual(json.loads(content[0].text), structured)
        return structured

    async def assemble(self, result, limit=15_000):
        fragments = []
        while True:
            self.assertTrue(result["partial"])
            self.assertEqual(result["offset"], sum(map(len, fragments)))
            fragments.append(result["json_fragment"])
            if not result["next_cursor"]:
                return json.loads("".join(fragments))
            result = await self.call("read_page", limit, cursor=result["next_cursor"])

    async def test_real_sdk_keeps_review_small_and_id_authoritative(self):
        self.assertTrue(version_info("0.3.1")["compatible"])
        self.assertFalse(version_info("0.3.0")["compatible"])
        self.assertGreater(_size(self.action), 250_000)
        before = copy.deepcopy(self.action)
        turn = await self.call("turn", 2000, room=ROOM, wait_seconds=0)
        self.assertEqual(turn["actions"][0]["action_id"], self.args()["action_id"])
        review = await self.call("describe_action", 6000, **self.args())
        self.assertNotIn("partial", review)
        self.assertEqual(review["diplomacy"]["current"]["terms"], [LAND])
        self.assertEqual(review["diplomacy"]["current"]["message"], "新附言")
        self.assertEqual(review["diplomacy"]["prior_revision_count"], 1)
        self.assertNotIn("旧附言", str(review))
        self.assertNotIn("不可见", str(review))
        self.assertNotIn("x-current-diplomatic-options", review["payload_schema"])
        response = review["payload_schema"]["properties"]["response"]
        self.assertEqual([x["properties"]["option"]["const"] for x in response["oneOf"]],
                         ["accept", "reject", "counter"])
        self.assertEqual(self.action, before)

    async def test_legacy_and_on_demand_territory_previews(self):
        args = {**self.args(), "term_type": "transfer_space", "source": "france"}
        menu = await self.call("diplomatic_term", 8000, **args)
        self.assertNotIn("partial", menu)
        self.assertNotIn("dynamic_control", str(menu))
        self.assertNotIn("丙城", str(menu))
        self.assertEqual(menu["candidates"]["territories"][0]["allowed_targets"], ["england", "scotland"])
        chosen = await self.call("diplomatic_term", 8000, **args, space="甲城", target="england")
        self.assertEqual(chosen["candidates"]["preview"], {"space": "甲城", "estimate": 1})
        self.assertEqual(self.query, {"transfer_space": "甲城", "transfer_target": "england"})
        self.options["territory_transfer_options_by_controller"]["france"] = [
            {"space": "甲城", "allowed_targets": ["england"]}]
        self.data["diplomatic_transfer_preview"] = {
            "space": "甲城", "controller_before": "france", "controller_after": "england", "estimate": 2}
        chosen = await self.call("diplomatic_term", 8000, **self.args(), term_type="transfer_space",
                                 space="甲城", target="england")
        self.assertEqual(chosen["candidates"]["preview"]["estimate"], 2)
        invalid = await self.call("diplomatic_term", 8000, **self.args(), term_type="transfer_space",
                                  space="甲城", target="papacy")
        self.assertEqual(invalid["candidates"], {"territories": []})

    async def test_other_terms_are_isolated_and_keep_ally_ownership(self):
        for kind, field in (("transfer_mercenaries", "source_spaces_by_faction"),
                            ("return_leader", "captured_leaders_by_captor"),
                            ("loan_fleets", "inventory_by_owner_by_faction")):
            item = await self.call("diplomatic_term", 8000, **self.args(), term_type=kind)
            self.assertNotIn("territories", item["candidates"])
            self.assertIn(field, item["candidates"])
            if kind == "loan_fleets":
                self.assertIn("scotland", item["candidates"][field]["france"])
        with self.assertRaises(PlayerError):
            await self.player.diplomatic_term(**self.args(), term_type="peace")

    async def test_proposal_and_peace_use_their_own_menu(self):
        terms = self.props["response"]["oneOf"][-1]["properties"]["terms"]
        self.props.clear()
        self.props["terms"] = terms
        for kind, minimum in (("propose_diplomatic_agreement", 1), ("make_peace", 0)):
            self.action["type"] = kind
            terms["minItems"] = minimum
            review = await self.call("describe_action", 6000, **self.args())
            self.assertEqual(review["payload_schema"]["properties"]["terms"]["minItems"], minimum)
            self.assertIn("transfer_space", review["term_types"])
            self.assertNotIn("peace", review["term_types"])

    async def test_final_confirmation_and_exhausted_quota_do_not_offer_counters(self):
        response = self.props["response"]
        response["oneOf"].pop()
        for final in (False, True):
            response["x-negotiation-rules"].update(final_confirmation=final, may_counter=False)
            review = await self.call("describe_action", 6000, **self.args())
            self.assertEqual(review["term_types"], [])
            with self.assertRaises(PlayerError):
                await self.player.diplomatic_term(**self.args(), term_type="transfer_space")

    async def test_history_is_opt_in_private_and_lossless(self):
        args = {"room": ROOM, "expected_version": 5, "negotiation_id": "example"}
        result = await self.call("inspect", 6000, **args)
        self.assertNotIn("旧附言", str(result))
        page = await self.call("inspect", 6000, **args, revision=1)
        record = await self.assemble(page, 6000)
        self.assertEqual(record["diplomacy"]["selected"]["message"], "旧附言" * 4000)
        with self.assertRaises(PlayerError):
            await self.player.inspect(ROOM, 5, negotiation_id="hidden")
        with self.assertRaises(PlayerError):
            await self.player.inspect(**args, revision=3)

    async def test_page_checks_version_seat_action_and_expiration(self):
        self.data["game"]["state"]["secret_diplomacy"][1]["message"] = '引号"\\\n😀' * 4000
        page = await self.call("describe_action", 6000, **self.args())
        cursor = page["next_cursor"]
        record = await self.assemble(page, 6000)
        self.assertEqual(record["diplomacy"]["current"]["message"], '引号"\\\n😀' * 4000)
        for obj, key, value in ((self.data, "my_faction", "papacy"), (self.data["game"], "version", 6),
                                (self.action, "title", "其他窗口")):
            with patch.dict(obj, {key: value}), self.assertRaises(PlayerError):
                await self.player.read_page(cursor)
        with patch("his_player_mcp.time.monotonic", return_value=float("inf")), self.assertRaises(PlayerError):
            await self.player.read_page(cursor)

    async def test_large_turn_pages_keep_each_action_and_ready_status(self):
        self.data["actions"] = [{"type": "example", "title": str(i)} for i in range(50)]
        page = await self.call("turn", 2000, room=ROOM, wait_seconds=0)
        actions = []
        while True:
            self.assertEqual(page["status"], "ready")
            actions.extend(page["actions"])
            if not page["next_cursor"]:
                break
            page = await self.call("read_page", 2000, cursor=page["next_cursor"])
        self.assertEqual([a["action_id"] for a in actions], list(map(_digest, self.data["actions"])))

    async def test_large_nondiplomatic_result_reassembles(self):
        self.data["actions"][0] = self.action = {"type": "example", "title": "示例",
                                                "payload_schema": {"enum": ["😀" * 40000]}}
        page = await self.call("describe_action", **self.args())
        self.assertEqual(await self.assemble(page), self.action)

    def full_world(self):
        self.action.clear()
        self.action.update(type="new_world_action", title="新世界行动", payload_schema={
            "properties": {"action": {"enum": ["colony", "explore", "conquer"]}},
        })
        world = {
            "discoveries": {key: {"faction": "england", "round": 3} for key in
                            ("st_lawrence", "great_lakes", "mississippi", "amazon", "pacific_strait")},
            "circumnavigation": {"faction": "england", "vp": 3, "round": 4},
            "conquered": {key: {"faction": "habsburg", "status": "depleted" if key == "maya" else "active"}
                          for key in ("maya", "aztec", "inca")},
            "colonies": {"france": [{"status": "established", "name": "甲", "marker_id": "内部"},
                                    {"status": "eliminated"}, {"status": "underway", "name": "乙"}]},
            "explorations": {"england": [{"status": "discovery"}, {"status": "underway"}]},
            "conquests": {"france": [{"status": "no_conquest"}]},
            "wealth_log": [{"private": "无关记录" * 1000}],
        }
        self.data["game"]["state"]["new_world"] = world
        return world

    async def test_world_turn_and_inspection_show_claims_not_history(self):
        self.full_world()
        before = copy.deepcopy(self.action)
        turn = await self.call("turn", 2000, room=ROOM, wait_seconds=0)
        self.assertEqual(turn["new_world"]["remaining"], {"explore": [], "conquer": []})
        self.assertEqual(turn["actions"][0]["action_id"], self.args()["action_id"])
        details = await self.call("describe_action", **self.args())
        summary = details["new_world"]
        result = await self.call("inspect", room=ROOM, expected_version=5, new_world=True)
        self.assertEqual(summary, result["new_world"])
        self.assertEqual(summary["remaining"], turn["new_world"]["remaining"])
        self.assertEqual(summary["discoveries"]["amazon"]["faction"], "england")
        self.assertEqual(summary["circumnavigation"]["vp"], 3)
        self.assertEqual(summary["conquered"]["maya"], {"faction": "habsburg", "status": "depleted"})
        self.assertEqual(summary["pending"], {"explore": {"england": 1}, "conquer": {}})
        self.assertEqual([x["name"] for x in summary["colonies"]["france"]], ["甲", "乙"])
        self.assertNotIn("marker_id", str(summary))
        self.assertNotIn("wealth_log", summary)
        self.assertNotIn("new_world", await self.call("inspect", room=ROOM, expected_version=5))
        self.assertEqual(before, self.action)
        with self.assertRaises(PlayerError):
            await self.player.inspect(ROOM, 4, new_world=True)

    async def test_full_world_rejects_voyages_before_post_but_permits_colony(self):
        self.full_world()
        for action in ("explore", "conquer"):
            with self.assertRaises(PlayerError):
                await self.player.submit(**self.args(), payload={"action": action})
        self.assertEqual(self.commands, [])
        await self.call("submit", **self.args(), payload={"action": "colony"})
        self.assertEqual([c["payload"] for c in self.commands], [{"action": "colony"}])

    async def test_globe_and_empires_are_independent_and_pending_does_not_claim(self):
        world = self.full_world()
        world["circumnavigation"] = None
        turn = await self.call("turn", 2000, room=ROOM, wait_seconds=0)
        self.assertEqual(turn["new_world"]["remaining"], {"explore": ["circumnavigation"], "conquer": []})
        await self.call("submit", **self.args(), payload={"action": "explore"})
        world["circumnavigation"] = {"faction": "france"}
        del world["conquered"]["inca"]
        del world["discoveries"]["pacific_strait"]
        turn = await self.call("turn", 2000, room=ROOM, wait_seconds=0)
        self.assertEqual(turn["new_world"]["remaining"], {"explore": [], "conquer": ["inca"]})
        await self.call("submit", **self.args(), payload={"action": "conquer"})
        with self.assertRaises(PlayerError):
            await self.player.submit(**self.args(), payload={"action": "explore"})
        del world["discoveries"]["amazon"]
        view = await self.call("inspect", room=ROOM, expected_version=5, new_world=True)
        self.assertEqual(view["new_world"]["remaining"]["explore"], ["amazon"])

    async def test_voyage_events_only_block_event_mode_for_exhausted_category(self):
        world = self.full_world()
        self.action.update(type="play_card", payload_schema={
            "properties": {"card_id": {"enum": ["4", "58", "83", "51"]}},
        })
        details = await self.call("describe_action", **self.args())
        self.assertEqual(details["new_world"]["remaining"], {"explore": [], "conquer": []})
        for card in ("4", "58", "83"):
            with self.assertRaises(PlayerError):
                await self.player.submit(**self.args(), payload={"card_id": card, "mode": "event"})
        self.assertEqual(self.commands, [])
        await self.call("submit", **self.args(), payload={"card_id": "4", "mode": "cp"})
        await self.call("submit", **self.args(), payload={"card_id": "51", "mode": "event"})
        del world["conquered"]["aztec"]
        await self.call("submit", **self.args(), payload={"card_id": "58", "mode": "event"})
        with self.assertRaises(PlayerError):
            await self.player.submit(**self.args(), payload={"card_id": "83"})
        self.assertEqual(len(self.commands), 3)

    async def test_missing_world_is_unknown_and_does_not_interfere_with_decisions(self):
        result = await self.call("inspect", room=ROOM, expected_version=5, new_world=True)
        self.assertEqual(result["new_world"]["remaining"], {"explore": None, "conquer": None})
        self.assertNotIn("new_world", await self.call("turn", 2000, room=ROOM, wait_seconds=0))
        world = self.full_world()
        del world["circumnavigation"]
        turn = await self.call("turn", 2000, room=ROOM, wait_seconds=0)
        self.assertEqual(turn["new_world"]["remaining"], {"explore": None, "conquer": []})
        self.action.update(type="resolve_decision", payload_schema={"x-new-world-exploration-choice-facts": {}})
        await self.call("submit", **self.args(), payload={"decision_id": "example", "response": {"option": "amazon"}})
        self.assertEqual(len(self.commands), 1)

    async def test_submit_checks_original_and_reading_receipt_never_posts_again(self):
        args = self.args()
        payload = {"decision_id": "diplomacy-example:r2", "response": {"option": "counter", "terms": [LAND]}}
        with self.assertRaises(PlayerError):
            await self.player.submit(ROOM, 4, args["action_id"], payload)
        with self.assertRaises(PlayerError):
            await self.player.submit(ROOM, 5, "unknown", payload)
        self.assertEqual(self.commands, [])
        receipt = await self.call("submit", **args, payload=payload)
        self.assertTrue(receipt["accepted"])
        self.assertEqual(len((await self.assemble(receipt))["events"]), 2000)
        self.assertEqual(len(self.commands), 1)
        self.assertEqual(self.commands[0]["payload"], payload)
        self.assertEqual(self.commands[0]["command_id"], receipt["command_id"])


if __name__ == "__main__":
    unittest.main()
