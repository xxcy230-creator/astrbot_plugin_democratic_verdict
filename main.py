"""民主裁决惩戒系统：被动触发，引用违规消息后由群友民主投票决定处置。"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
import uuid

import aiohttp

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Plain
from astrbot.api.star import Context, Star, register
from astrbot.core.message.message_event_result import MessageChain

OPTIONS = [
    ("A", "警告", False, False),
    ("B", "撤回", True, False),
    ("C", "撤回并警告", True, False),
    ("D", "禁言", False, True),
    ("E", "撤回并禁言", True, True),
    ("F", "禁言并警告", False, True),
    ("G", "撤回并禁言并警告", True, True),
]

HELP_TEXT = (
    "⚖️ 民主裁决惩戒系统 使用说明\n"
    "1) 先长按/引用那条违规消息\n"
    "2) 再发送指令：\n"
    "   /请求裁决 <违规原因>\n"
    "   /请求撤回 <违规原因>\n"
    "   /请求撤回并裁决 <违规原因>\n"
    "3) 机器人读取引用内容 -> AI 初步判断 -> 发起民主投票\n"
    "4) 群友发送字母 A~G 投票（每人1票）：\n"
    "   A 警告   B 撤回   C 撤回并警告\n"
    "   D 禁言   E 撤回并禁言   F 禁言并警告   G 撤回并禁言并警告\n"
    "5) 票数达到阈值或监听窗口结束，按最高票执行处置\n"
    "（仅群聊可用；管理员/群主默认受保护）"
)


@register(
    "astrbot_plugin_democratic_verdict",
    "xxcy230-creator",
    "民主裁决惩戒系统：引用消息后由群友投票决定警告/撤回/禁言",
    "v1.0.0",
)
class DemocraticVerdict(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.conf = config or {}
        self._votes: dict[str, dict] = {}
        self._task_counter = 0
        logger.warning("[民主裁决] v1.0.0 已加载（被动触发，无 LLM 工具）")

    # ---------- 配置 ----------
    def _b(self, key: str, default: bool) -> bool:
        v = self.conf.get(key, default)
        if isinstance(v, str):
            return v.strip().lower() in ("1", "true", "yes", "on")
        return bool(v)

    def _i(self, key: str, default: int, lo: int, hi: int) -> int:
        try:
            v = int(self.conf.get(key, default))
        except Exception:
            v = default
        return max(lo, min(hi, v))

    def _durations(self) -> list[int]:
        raw = str(self.conf.get("option_durations_minutes", "") or "5,15,30,60,120,600,1200")
        out = []
        for p in raw.replace("，", ",").split(","):
            try:
                out.append(max(1, int(float(p.strip()))))
            except Exception:
                out.append(60)
        defaults = [5, 15, 30, 60, 120, 600, 1200]
        while len(out) < 7:
            out.append(defaults[len(out)])
        return out[:7]

    # ---------- 工具 ----------
    @staticmethod
    def _strip_prefix(text: str) -> str:
        for p in ("请求撤回并裁决", "请求裁决", "请求撤回"):
            for pre in ("/" + p, p):
                if (text or "").startswith(pre):
                    return text[len(pre):].strip()
        return (text or "").strip()

    @staticmethod
    def _find_reply(event: AstrMessageEvent):
        for seg in event.get_messages():
            if seg.__class__.__name__ == "Reply":
                return seg
        return None

    def _is_protected(self, event: AstrMessageEvent, uid: str, role: str = "") -> bool:
        if not self._b("protect_admins", True):
            return False
        try:
            cfg = self.context.get_config(event.unified_msg_origin)
            admins = {str(x) for x in (cfg.get("admins_id") or [])}
            if str(uid) in admins:
                return True
        except Exception:
            pass
        if role in ("admin", "owner"):
            return True
        return False

    async def _get_llm(self, event: AstrMessageEvent):
        pid = str(self.conf.get("judge_provider_id", "") or "").strip()
        try:
            if pid:
                return await self.context.provider_manager.get_provider_by_id(pid)
            return await self.context.get_using_provider_async(event.unified_msg_origin)
        except Exception:
            return None

    async def _caption_image(self, url: str, data: bytes | None = None) -> str:
        pid = str(self.conf.get("caption_provider_id", "") or "").strip()
        if not pid:
            return ""
        try:
            if data is None:
                timeout = aiohttp.ClientTimeout(total=20)
                async with aiohttp.ClientSession(timeout=timeout) as s:
                    async with s.get(url) as r:
                        if r.status != 200:
                            return ""
                        data = await r.read()
            b64 = base64.b64encode(data).decode()
            prov = await self.context.provider_manager.get_provider_by_id(pid)
            if prov is None:
                return ""
            resp = await prov.text_chat(
                prompt="请客观描述这张图片的内容，尽量读出关键文字，不要编造。",
                image_urls=[f"data:image/jpeg;base64,{b64}"],
            )
            text = getattr(resp, "completion_text", None) or ""
            return text.strip()[:400]
        except Exception as e:
            logger.warning(f"[民主裁决] 图片转述失败: {e}")
            return ""

    async def _read_quoted(self, event: AstrMessageEvent, reply_id: str) -> dict | None:
        """读取被引用的消息，返回 {uid, name, text, summary, unknown}。"""
        bot = getattr(event, "bot", None)
        payload = None
        if bot is not None:
            try:
                payload = await bot.call_action("get_msg", message_id=int(reply_id))
            except Exception as e:
                logger.warning(f"[民主裁决] get_msg 失败: {e}")
        data = (payload or {}).get("data") or payload or {}
        msg = data.get("message") or []
        sender = data.get("sender") or {}
        uid = str(sender.get("user_id") or "")
        role = str(sender.get("role") or "")
        name = str(sender.get("card") or sender.get("nickname") or uid or "未知成员")
        if not msg:
            # 回退：尝试用 Reply.chain
            seg = self._find_reply(event)
            chain = getattr(seg, "chain", None) if seg else None
            text = ""
            for c in (chain or []):
                try:
                    text += str(getattr(c, "text", "") or "")
                except Exception:
                    pass
            return {"uid": uid or str(getattr(seg, "sender_id", "") or ""), "name": name,
                    "role": role, "text": text.strip(), "summary": text.strip() or "（无文字内容）", "unknown": ""}

        texts, images, unknown = [], [], []
        for seg in msg:
            if not isinstance(seg, dict):
                continue
            t = seg.get("type")
            d = seg.get("data") or {}
            if t == "text":
                texts.append(str(d.get("text") or ""))
            elif t == "image":
                u = d.get("url") or d.get("file") or ""
                if str(u).startswith("http"):
                    images.append(str(u))
            elif t == "at":
                texts.append("@" + str(d.get("qq") or ""))
            elif t in ("video", "record", "file", "forward", "json", "xml", "share"):
                unknown.append(t)

        descs = []
        for u in images[:3]:
            c = await self._caption_image(u)
            descs.append(f"[图片] {c}" if c else "[图片]（无法识别内容）")

        body = " ".join(x for x in texts if x).strip()
        summary = body
        if descs:
            summary = (summary + "\n" + "\n".join(descs)).strip()
        if unknown:
            summary += "\n（包含无法解析的内容：%s）" % "、".join(sorted(set(unknown)))
        return {"uid": uid, "name": name, "role": role, "text": body,
                "summary": summary or "（无文字内容）", "unknown": ",".join(unknown)}

    async def _judge(self, event: AstrMessageEvent, reason: str, quoted: dict) -> str:
        prov = await self._get_llm(event)
        if prov is None:
            return "无法判断（未找到可用模型）"
        prompt = (
            "你是群聊内容审核助手。一名群友引用了下面这条消息并举报违规（辱骂、人身攻击、骚扰、色情低俗、违法、广告刷屏等）。\n"
            f"举报原因：{reason}\n"
            f"被举报消息（发送者：{quoted.get('name')}）的内容：\n{quoted.get('summary')}\n"
            "请只输出两行，不要多余解释：\n"
            "判断: 违规 / 不违规 / 无法判断\n"
            "理由: 一句话说明"
        )
        try:
            resp = await prov.text_chat(prompt=prompt)
            text = (getattr(resp, "completion_text", None) or str(resp or "")).strip()
            return text[:300] if text else "无法判断"
        except Exception as e:
            logger.warning(f"[民主裁决] AI 判断失败: {e}")
            return "无法判断（AI 调用失败）"

    # ---------- 开始投票 ----------
    async def _start_vote(self, event: AstrMessageEvent, cmd_kind: str):
        if not self._b("enable", True):
            return "民主裁决系统未开启。"
        try:
            if event.get_message_type() is None or "Group" not in str(event.get_message_type()):
                return "该指令只能在群聊中使用。"
        except Exception:
            pass
        umo = event.unified_msg_origin
        if umo in self._votes:
            return "本群已有一场进行中的投票，请先等待它结束。"

        reason = self._strip_prefix(event.message_str or "")
        if not reason:
            return f"请带上违规原因，例如：/{cmd_kind} 人身攻击"

        reply = self._find_reply(event)
        if reply is None or not getattr(reply, "id", None):
            return "请先引用（回复）那条违规消息，再发送这个指令。"

        reply_id = str(reply.id)
        quoted = await self._read_quoted(event, reply_id)
        if not quoted or not quoted.get("uid"):
            return "无法读取被引用的消息（可能已撤回或不在缓存中）。"

        target = str(quoted["uid"])
        if target == str(event.get_self_id()):
            return "不能对被机器人自己的消息发起裁决。"
        if self._is_protected(event, target, str(quoted.get("role") or "")):
            return "对方是管理员/群主，受保护，不能发起裁决。"

        loop = asyncio.get_running_loop()
        judge_text = await self._judge(event, reason, quoted)
        duration = self._durations()
        threshold = self._i("vote_threshold", 5, 1, 99)
        window = self._i("vote_window_seconds", 300, 20, 86400)

        label = cmd_kind
        dur_hint = " / ".join(
            f"{O[0]}={duration[i]}分" for i, O in enumerate(OPTIONS) if O[3]
        )
        lines = [
            "⚖️ 民主裁决 · 已发起投票",
            f"发起指令：/{label}",
            f"举报人：{event.get_sender_name()}",
            f"被举报人：{quoted.get('name')}（QQ {target}）",
            f"违规原因：{reason}",
            f"引用内容摘要：{quoted.get('summary')}",
            f"AI 初步判断：{judge_text}",
            "————————————",
            "请群友发送字母投票（每人 1 票）：",
        ]
        for i, (letter, name, recall, mute) in enumerate(OPTIONS):
            extra = f"（{duration[i]} 分钟）" if mute else ""
            lines.append(f"{letter}. {name}{extra}")
        lines += [
            "————————————",
            f"⏳ 监听窗口 {window} 秒；达到 {threshold} 票立即裁决；禁言时长 {dur_hint}",
        ]
        vote_text = "\n".join(lines)

        vote_id = uuid.uuid4().hex[:8]
        v = {
            "id": vote_id,
            "platform": umo.split(":")[0],
            "umo": umo,
            "group_id": str(event.get_group_id() or ""),
            "initiator": str(event.get_sender_id()),
            "initiator_name": event.get_sender_name(),
            "target": target,
            "target_name": quoted.get("name"),
            "reason": reason,
            "kind": label,
            "quoted_msg_id": reply_id,
            "summary": quoted.get("summary"),
            "judge": judge_text,
            "votes": {},       # uid -> (letter, nick)
            "threshold": threshold,
            "deadline": time.time() + window,
            "window": window,
            "started": time.time(),
            "finished": False,
            "task": None,
        }
        self._votes[umo] = v
        v["task"] = asyncio.create_task(self._vote_timeout(umo, vote_id, window))
        return vote_text

    async def _vote_timeout(self, umo: str, vote_id: str, window: int):
        try:
            await asyncio.sleep(window)
        except asyncio.CancelledError:
            return
        v = self._votes.get(umo)
        if v and v.get("id") == vote_id and not v.get("finished"):
            await self._finish_vote(umo, reason="投票窗口结束")

    # ---------- 投票监听 ----------
    @filter.event_message_type(filter.EventMessageType.ALL, priority=500000)
    async def on_vote_message(self, event: AstrMessageEvent):
        umo = event.unified_msg_origin
        v = self._votes.get(umo)
        if not v or v.get("finished"):
            return
        text = (event.message_str or "").strip()
        m = re.match(r"^[A-Ga-g]$", text)
        if not m:
            return
        uid = str(event.get_sender_id())
        if uid in v["votes"]:
            yield event.plain_result("你已投过票啦（每人只能投 1 票）。")
            event.stop_event()
            return
        letter = text.upper()
        v["votes"][uid] = (letter, event.get_sender_name())
        total = len(v["votes"])
        counts = {k: 0 for k, *_ in OPTIONS}
        for lt, _n in v["votes"].values():
            counts[lt] = counts.get(lt, 0) + 1
        if total >= v["threshold"]:
            event.stop_event()
            await self._finish_vote(umo, reason=f"票数达到阈值（{v['threshold']}）")
            return
        yield event.plain_result(
            f"✅ 已记录 {event.get_sender_name()} 的投票：{letter}（{total}/{v['threshold']}）"
        )
        event.stop_event()

    async def _finish_vote(self, umo: str, reason: str = ""):
        v = self._votes.pop(umo, None)
        if not v or v.get("finished"):
            return
        v["finished"] = True
        try:
            if v.get("task") and not v["task"].done():
                v["task"].cancel()
        except Exception:
            pass
        votes = v.get("votes") or {}
        if not votes:
            await self._send_to_umo(umo, f"⚖️ 民主裁决：{reason or '窗口结束'}，但无人投票，本次投票作废。")
            return

        counts = {}
        for lt, _n in votes.values():
            counts[lt] = counts.get(lt, 0) + 1
        # 取最高票；平票按 A→G 顺序
        best = None
        for letter, *_rest in OPTIONS:
            if counts.get(letter, 0) <= 0:
                continue
            if best is None or counts[letter] > counts[best]:
                best = letter
        letter = best or "A"
        opt = next(o for o in OPTIONS if o[0] == letter)
        _l, name, do_recall, do_mute = opt
        durations = self._durations()
        idx = [o[0] for o in OPTIONS].index(letter)
        minutes = durations[idx]

        results = []
        # 用平台实例的 bot 对象执行动作（通过 OneBot 客户端）
        bot = await self._get_bot(v)

        if do_recall:
            if not self._b("recall_quoted", True):
                results.append("撤回：已禁用，未执行")
            elif bot is None:
                results.append("撤回：失败（找不到协议端）")
            else:
                try:
                    await bot.call_action("delete_msg", message_id=int(v["quoted_msg_id"]))
                    results.append("撤回：✅ 已撤回被举报消息")
                except Exception as e:
                    logger.warning(f"[民主裁决] 撤回失败: {e}")
                    results.append(f"撤回：❌ 失败（{e}）")
        if do_mute:
            if bot is None:
                results.append(f"禁言：失败（找不到协议端，应禁言 {minutes} 分钟）")
            else:
                try:
                    await bot.call_action(
                        "set_group_ban",
                        group_id=int(v["group_id"] or 0),
                        user_id=int(v["target"]),
                        duration=minutes * 60,
                    )
                    results.append(f"禁言：✅ 已禁言 {minutes} 分钟")
                except Exception as e:
                    logger.warning(f"[民主裁决] 禁言失败: {e}")
                    results.append(f"禁言：❌ 失败（{e}）")

        # 警告通过发群消息实现
        warn_line = None
        if letter in ("A", "C", "F", "G"):
            warn_line = f"⚠️ @{v['target']} 收到一次警告（原因：{v['reason']}）"

        tally = " ".join(f"{k}:{counts.get(k, 0)}" for k, *_ in OPTIONS)
        msg_lines = [
            f"⚖️ 民主裁决结果（{reason or '投票结束'}）",
            f"被举报人：{v.get('target_name')}（QQ {v.get('target')}）",
            f"原因：{v.get('reason')}",
            f"票数：{tally}",
            f"最终处置：{letter}. {name}",
        ]
        if results:
            msg_lines.append("执行结果：" + "；".join(results))
        if warn_line:
            msg_lines.append(warn_line)
        await self._send_to_umo(umo, "\n".join(msg_lines))

    async def _get_bot(self, v: dict):
        wanted = str(v.get("platform") or "")
        try:
            insts = self.context.platform_manager.get_insts()
            if isinstance(insts, dict):
                insts = list(insts.values())
            for inst in insts:
                try:
                    pid = str(getattr(inst.meta(), "id", "") or "")
                    if wanted and pid and pid != wanted:
                        continue
                    bot = getattr(inst, "bot", None) or getattr(inst, "client", None)
                    if bot is not None and hasattr(bot, "call_action"):
                        return bot
                except Exception:
                    continue
        except Exception:
            pass
        return None

    async def _send_to_umo(self, umo: str, text: str):
        try:
            await self.context.send_message(umo, MessageChain([Plain(text)]))
        except Exception as e:
            logger.warning(f"[民主裁决] 发送结果消息失败: {e}")

    # ---------- 指令入口 ----------
    @filter.command("请求裁决")
    async def cmd_request_verdict(self, event: AstrMessageEvent):
        msg = await self._start_vote(event, "请求裁决")
        yield event.plain_result(msg)

    @filter.command("请求撤回")
    async def cmd_request_recall(self, event: AstrMessageEvent):
        msg = await self._start_vote(event, "请求撤回")
        yield event.plain_result(msg)

    @filter.command("请求撤回并裁决")
    async def cmd_request_recall_verdict(self, event: AstrMessageEvent):
        msg = await self._start_vote(event, "请求撤回并裁决")
        yield event.plain_result(msg)

    @filter.command("裁决说明", alias={"民主裁决说明"})
    async def cmd_help(self, event: AstrMessageEvent):
        yield event.plain_result(HELP_TEXT)
