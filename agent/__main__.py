"""Точка входа: python -m agent"""

from __future__ import annotations

import html
import logging
import shutil
import signal
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from agent import coder, gigs, keepalive, prompts, report, workspace
from agent.gist_state import GistState
from agent.config import AgentConfig, ConfigError
from agent.gemini import Gemini, GeminiError
from agent.github import AccountMismatch, GhError, GitHub
from agent.superteam_agent import SuperteamAgent, SuperteamAgentError
from agent import superteam_agent
from agent.writer import ClaudeWriter, Writer
from agent.state import (
    ACTIVE_STAGES, AWAITING_POST, DRAFTING, DROPPED, POSTED, PR_OPENED, REVIEW, WORKING, Task, TaskStore,
    utc_now,
)
from agent.telegram import Bot, TelegramError, keyboard

log = logging.getLogger("bounty_agent")
esc = html.escape

MAINTAINER_ROLES = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
WATCH_GIVE_UP_DAYS = 14
# Отклик без ответа держит место в очереди столько; следим за ним дальше до WATCH_GIVE_UP_DAYS.
SLOT_HOLD = timedelta(days=3)
# Баунти разбирают за часы: стоявшую в очереди дольше задачу не берём.
QUEUE_TTL = timedelta(hours=48)
DRAFT_RETRY_AFTER = timedelta(hours=1)
DRAFT_MAX_FAILURES = 3
# Черновик отклика на заказ, который не отправили за двое суток, уже не нужен: на заказе десятки ставок.
GIG_DRAFT_TTL = timedelta(hours=48)

CALLBACK_ACK = {
    "take": "пишу черновик…",
    "skip": "пропущено",
    "post": "отправляю…",
    "redo": "переписываю…",
    "drop": "отменено",
    "work": "запускаю…",
    "pr": "открываю PR…",
    "gig": "пишу отклик…",
    "gigsent": "отмечено",
}


def clean_draft(text: str) -> str:
    """Снимает обёртки, которые модель иногда добавляет: кавычки и ```-блок (в любом порядке)."""
    text = text.strip()
    for _ in range(2):
        text = text.strip().strip('"').strip()
        if len(text) >= 6 and text.startswith("```") and text.endswith("```"):
            first, _, rest = text[3:-3].partition("\n")
            # Первая строка блока — пусто или тег языка ("text"), её выкидываем.
            text = rest if " " not in first.strip() else text[3:-3]
    return text.strip()


def _older(stamp: str, age: timedelta, now: datetime) -> bool:
    try:
        return now - datetime.fromisoformat(stamp.replace("Z", "+00:00")) >= age
    except ValueError:
        return True


def issue_link(task: Task) -> str:
    if task.kind == "gig":
        return f'<a href="{esc(task.url)}">{esc(report._name(task))}</a>'
    return f'<a href="{esc(task.url)}">{esc(task.repo)}#{task.number}</a>'


class App:
    def __init__(self, cfg: AgentConfig, bot: Bot, gemini: Gemini, gh: GitHub, store: TaskStore,
                 claude: coder.ClaudeCoder | None = None) -> None:
        self.cfg = cfg
        self.bot = bot
        # Gemini пишет только сообщения; код — только Claude.
        self.gemini = gemini
        self.claude = claude or coder.ClaudeCoder(cfg.claude_bin, cfg.claude_model, cfg.coder_timeout)
        self.gh = gh
        self.store = store
        self.superteam = (SuperteamAgent(cfg.superteam_agent_key)
                          if cfg.superteam_agent_key and cfg.superteam_telegram else None)
        self.started = time.monotonic()
        self.callbacks: dict[str, Callable[[str], None]] = {
            "take": self.on_take,
            "skip": self.on_skip,
            "post": self.on_post,
            "redo": self.on_redo,
            "drop": self.on_drop,
            "work": self.on_work,
            "pr": self.on_pr,
            "gig": self.on_gig,
            "gigsent": self.on_gig_sent,
        }

    # ------------------------------------------------------------ loop

    def run_forever(self) -> None:
        self.gh.ensure_account()
        log.info("Агент запущен: gh=%s, модель=%s", self.cfg.github_user, self.cfg.gemini_model)
        active = len(self.store.by_stage(*ACTIVE_STAGES))
        mode = (f"автоматический режим: сам беру до {self.cfg.auto_max_offers_per_day} задач в день, "
                f"тебе только уведомления" if self.cfg.auto_mode else "ручной режим: жду твоих кнопок")
        self.bot.send(f"🟢 агент запущен, задач в работе: {active}, {mode}. /status — задачи, /report — отчёт")
        # Работа, прерванная перезапуском агента, сама не продолжится — предлагаем перезапуск.
        for task in self.store.by_stage(WORKING):
            self._offer_retry(task, "агент перезапускался, работа прервана")
        # Черновик, не дописанный из‑за перезапуска или сбоя Gemini, тоже предлагаем повторить.
        for task in self.store.by_stage(DRAFTING):
            task.message_ids.append(self.bot.send(
                f"✍️ черновик для {issue_link(task)} не готов, агент перезапускался",
                keyboard([("🔁 написать", f"redo:{task.key}"), ("отмена", f"drop:{task.key}")]),
            ))
            self.store.put(task)
        next_watch = next_scan = 0.0
        while True:
            if self.cfg.scan_repo and time.monotonic() >= next_scan:
                next_scan = time.monotonic() + self.cfg.scan_interval
                try:
                    # Пропуск, если сканер недавно отработал по cron: запас 2 минуты на задержки.
                    self.gh.trigger_scan(self.cfg.scan_repo, self.cfg.scan_workflow, self.cfg.scan_interval - 120)
                except Exception as exc:  # noqa: BLE001 — сбой запуска не должен ронять агента
                    log.warning("Не удалось запустить сканер: %s", exc)
            if report.is_due(report.utc_now(), self.cfg.report_hour, self.store.last_report):
                self.send_report(daily=True)
            if time.monotonic() >= next_watch:
                next_watch = time.monotonic() + self.cfg.watch_interval
                try:
                    self.watch()
                except Exception as exc:  # noqa: BLE001
                    log.exception("Ошибка наблюдателя")
                    self.notify_error(exc)
            try:
                updates = self.bot.get_updates(self.store.offset)
            except TelegramError as exc:
                log.error("getUpdates: %s", exc)
                time.sleep(10)
                continue
            for update in updates:
                # Offset сохраняем до обработки: упавший апдейт не должен крутиться бесконечно.
                self.store.offset = update["update_id"] + 1
                self.store.save()
                try:
                    self.handle_update(update)
                except Exception as exc:  # noqa: BLE001 — один апдейт не должен ронять агента
                    log.exception("Ошибка обработки апдейта")
                    self.notify_error(exc)

    def send_report(self, daily: bool = False) -> None:
        now = report.utc_now()
        scan, seen = report.collect(self.gh, self.cfg.scan_repo, self.cfg.scan_workflow, now)
        text = report.build(list(self.store.tasks.values()), self.store.stats, scan, seen,
                            time.monotonic() - self.started, now)
        try:
            self.bot.send(text)
        except TelegramError:
            log.exception("Отчёт не отправился")
        if daily:
            # Дату ставим и при сбое отправки: иначе отчёт пытался бы уйти на каждом круге цикла.
            self.store.last_report = now.strftime("%Y-%m-%d")
            self.store.stats = {}
            self.store.save()

    def notify_error(self, exc: Exception) -> None:
        self.store.bump("errors")
        try:
            self.bot.send(f"⚠️ ошибка: <code>{esc(str(exc)[:500])}</code>")
        except TelegramError:
            log.exception("Не удалось отправить ошибку в Telegram")

    def _authorized(self, user_id: Any, chat_id: Any) -> bool:
        return user_id == self.cfg.tg_owner_id and str(chat_id) == self.cfg.tg_chat_id

    def handle_update(self, update: dict[str, Any]) -> None:
        if callback := update.get("callback_query"):
            message = callback.get("message") or {}
            if not self._authorized((callback.get("from") or {}).get("id"), (message.get("chat") or {}).get("id")):
                log.warning("Нажатие от чужого пользователя %s проигнорировано", (callback.get("from") or {}).get("id"))
                self.bot.answer_callback(callback["id"], "нет доступа")
                return
            action, _, key = (callback.get("data") or "").partition(":")
            handler = self.callbacks.get(action)
            self.bot.answer_callback(callback["id"], CALLBACK_ACK.get(action, ""))
            if handler is None or not key:
                log.warning("Неизвестная кнопка %r", callback.get("data"))
                return
            if message.get("message_id"):
                self.bot.clear_buttons(message["message_id"])
            handler(key)
            return

        message = update.get("message") or {}
        if not message or not self._authorized((message.get("from") or {}).get("id"), (message.get("chat") or {}).get("id")):
            return
        text = (message.get("text") or "").strip()
        if not text:
            return
        if text.startswith("/status"):
            self.on_status()
            return
        if text.startswith("/report"):
            self.send_report()
            return
        reply_to = (message.get("reply_to_message") or {}).get("message_id")
        task = self.store.by_message(reply_to) if reply_to else None
        if task:
            self.on_instruction(task, text)

    # -------------------------------------------------------- handlers

    def on_take(self, key: str) -> None:
        existing = self.store.get(key)
        if existing and existing.stage in ACTIVE_STAGES:
            self.bot.send(f"уже в работе: {issue_link(existing)} ({existing.stage})")
            return
        issue = self.gh.issue(key)
        if issue is None:
            self.bot.send("не нашёл этот issue, возможно его удалили")
            return
        task = Task(key=key, repo=issue["repo"], number=issue["number"], title=issue["title"], url=issue["url"])
        if issue["state"] != "OPEN":
            self.bot.send(f"{issue_link(task)} уже закрыт")
            return
        others = [a for a in issue["assignees"] if a.lower() != self.cfg.github_user.lower()]
        if others:
            self.bot.send(f"{issue_link(task)} уже назначен на {esc(', '.join(others))}")
            return
        task.ai_policy = self.gh.ai_policy(task.repo)
        try:
            task.approved_examples = self.gh.approved_applications(task.repo, task.number, self.cfg.github_user)
        except GhError as exc:
            log.warning("Не нашёл одобренных откликов в %s: %s", task.repo, exc)
        self.store.put(task)
        self.write_draft(task, issue)

    def write_draft(self, task: Task, issue: dict[str, Any]) -> None:
        style = prompts.load_style(self.cfg.style_file)
        if task.draft_mode == "reply":
            system = prompts.reply_system(style)
            prompt = prompts.reply_prompt(issue, task.reply_to_comment, task.instructions)
        else:
            system = prompts.comment_system(style)
            prompt = prompts.comment_prompt(issue, task.instructions, task.approved_examples)
        try:
            draft = self.gemini.text(system, prompt)
        except GeminiError as exc:
            task.draft_failures += 1
            if self.cfg.auto_mode and task.draft_failures >= DRAFT_MAX_FAILURES:
                self._drop(task, f"⚠️ {issue_link(task)}: {task.draft_failures} раза не смог написать ответ, "
                                 f"снимаю: <code>{esc(str(exc)[:300])}</code>")
                return
            task.stage = DRAFTING
            msg_id = self.bot.send(
                f"⚠️ не смог написать ответ для {issue_link(task)}: <code>{esc(str(exc)[:300])}</code>",
                keyboard([("🔁 ещё раз", f"redo:{task.key}"), ("отмена", f"drop:{task.key}")]),
            )
            task.message_ids.append(msg_id)
            self.store.put(task)
            return
        self._count_text()
        task.draft = clean_draft(draft)
        task.draft_failures = 0
        if task.draft.strip(" .").upper() == "SKIP":
            # Модель видит, что задача не по силам или денег никто не предлагает: не отправляем.
            self._drop(task, f"✋ не беру {issue_link(task)}: нужно то, чего нет, или это не предложение оплаты")
            return
        task.stage = AWAITING_POST
        if self.cfg.auto_mode:
            self.store.put(task)
            self.on_post(task.key)
            return
        self.send_draft_card(task)

    def _count_text(self) -> None:
        author = getattr(self.gemini, "last_author", "")
        if author:
            self.store.bump(f"texts_{author}")

    def _cleanup(self, task: Task) -> None:
        """На сервере клон после закрытия задачи не нужен: diff уже отправлен в Telegram."""
        if not self.cfg.clean_workdirs or not task.workdir:
            return
        path = Path(task.workdir)
        # Удаляем только папки внутри WORK_DIR — на случай испорченного состояния.
        if path.resolve().is_relative_to(self.cfg.work_dir.resolve()) and path.exists():
            shutil.rmtree(path, ignore_errors=True)
            log.info("Удалил рабочую копию %s", path)
        task.workdir = ""

    def send_draft_card(self, task: Task) -> None:
        lines = [
            f"✍️ <b>ответ для {issue_link(task)}</b>",
            f"<blockquote>{esc(task.draft)}</blockquote>",
        ]
        if task.approved_examples and task.draft_mode == "offer":
            who = ", ".join(ex["login"] for ex in task.approved_examples)
            lines.append(f"<i>учёл одобренные отклики в этом репо: {esc(who)}</i>")
        if task.ai_policy:
            lines.append(f"⚠️ <b>в правилах репо есть про ai:</b>\n<i>{esc(task.ai_policy)}</i>")
        lines.append("<i>ответь на это сообщение текстом, чтобы поправить</i>")
        msg_id = self.bot.send(
            "\n\n".join(lines),
            keyboard([("✅ отправить", f"post:{task.key}"), ("🔁 переписать", f"redo:{task.key}")],
                     [("отмена", f"drop:{task.key}")]),
        )
        task.message_ids.append(msg_id)
        self.store.put(task)

    def on_skip(self, key: str) -> None:
        log.info("Пропущено: %s", key)

    def on_post(self, key: str) -> None:
        task = self.store.get(key)
        if not task or task.stage != AWAITING_POST:
            self.bot.send("этот черновик уже неактуален")
            return
        issue = self.gh.issue(key)
        if issue is None or issue["state"] != "OPEN":
            task.stage = DROPPED
            self.store.put(task)
            self.bot.send(f"{issue_link(task)} закрыт или удалён, не отправляю")
            return
        try:
            comment = self.gh.post_comment(task.repo, task.number, task.draft)
        except (AccountMismatch, GhError) as exc:
            self.bot.send(f"⚠️ не отправилось: <code>{esc(str(exc)[:500])}</code>")
            self.send_draft_card(task)
            return
        task.comment_id, task.comment_url = comment["id"], comment["url"]
        task.posted_at = utc_now()
        task.stage = POSTED
        task.draft_mode, task.reply_to_comment, task.instructions = "offer", "", []
        self.store.put(task)
        self.store.bump("posted")
        quote = f"\n<blockquote>{esc(task.draft)}</blockquote>" if self.cfg.auto_mode else ""
        self.bot.send(f'📨 <a href="{esc(comment["url"])}">ответ опубликован</a> в {issue_link(task)}. '
                      f"слежу за ответом мейнтейнера{quote}")

    def on_redo(self, key: str) -> None:
        task = self.store.get(key)
        if not task or task.stage not in (DRAFTING, AWAITING_POST):
            self.bot.send("этот черновик уже неактуален")
            return
        if task.kind == "gig":
            self.write_gig_draft(task)
            return
        issue = self.gh.issue(key)
        if issue is None:
            self.bot.send("не нашёл этот issue, возможно его удалили")
            return
        self.write_draft(task, issue)

    # ------------------------------------------------------------ gigs

    def on_gig(self, key: str) -> None:
        """Заказ Freelancer/Superteam: только черновик отклика, отправляет человек."""
        if not gigs.is_gig_key(key):
            self.bot.send("непонятный заказ, кнопка устарела")
            return
        existing = self.store.get(key)
        if existing and existing.stage in ACTIVE_STAGES:
            self.bot.send(f"черновик уже есть: {issue_link(existing)}")
            return
        task = Task(key=key, repo=gigs.PLATFORM_NAMES[key.split(":", 1)[0]], number=0,
                    title="", url="", kind="gig")
        self.write_gig_draft(task)

    def write_gig_draft(self, task: Task) -> None:
        try:
            detail = gigs.fetch_detail(task.key)
        except gigs.GigError as exc:
            if task.stage in ACTIVE_STAGES and task.title:
                task.stage = DROPPED
                self.store.put(task)
            self.bot.send(f"не открыл заказ{' ' + issue_link(task) if task.url else ''}: {esc(str(exc))}")
            return
        task.title, task.url = detail["title"], detail["url"]
        task.stage = DRAFTING
        self.store.put(task)
        style = prompts.load_style(self.cfg.style_file)
        profile = prompts.load_style(self.cfg.gig_profile_file)
        try:
            draft = self.gemini.text(prompts.gig_system(style, profile), prompts.gig_prompt(detail, task.instructions))
        except GeminiError as exc:
            task.message_ids.append(self.bot.send(
                f"⚠️ не смог написать отклик для {issue_link(task)}: <code>{esc(str(exc)[:300])}</code>",
                keyboard([("🔁 ещё раз", f"redo:{task.key}"), ("отмена", f"drop:{task.key}")]),
            ))
            self.store.put(task)
            return
        self._count_text()
        self.store.bump("gig_drafts")
        task.draft = clean_draft(draft)
        task.stage = AWAITING_POST
        lines = [
            f"💼 <b>отклик на {issue_link(task)}</b> · {esc(detail.get('budget') or '')}",
            f"<blockquote>{esc(task.draft)}</blockquote>",
        ]
        if detail.get("agent_access") == "HUMAN_ONLY":
            lines.append("<i>заказ только для людей: отправь от себя и проверь, что текст звучит по-твоему</i>")
        lines.append("<i>скопируй и отправь сам на площадке. [в скобках] — впиши своё. "
                     "ответь на это сообщение текстом, чтобы поправить</i>")
        task.message_ids.append(self.bot.send(
            "\n\n".join(lines),
            keyboard([("✅ отправил", f"gigsent:{task.key}"), ("🔁 переписать", f"redo:{task.key}")],
                     [("отмена", f"drop:{task.key}")]),
        ))
        self.store.put(task)

    def on_gig_sent(self, key: str) -> None:
        task = self.store.get(key)
        if not task or task.kind != "gig" or task.stage != AWAITING_POST:
            self.bot.send("этот черновик уже неактуален")
            return
        # Ответ клиента приходит на площадке, следить за ним бот не умеет: задача закрыта.
        task.stage = DROPPED
        task.posted_at = utc_now()
        self.store.put(task)
        self.store.bump("gig_sent")
        self.bot.send(f"👍 записал: отклик на {issue_link(task)} отправлен")

    def on_drop(self, key: str) -> None:
        task = self.store.get(key)
        if task and task.stage in ACTIVE_STAGES:
            task.stage = DROPPED
            self._cleanup(task)
            self.store.put(task)
            note = f"\nрабочая копия осталась в <code>{esc(task.workdir)}</code>" if task.workdir else ""
            self.bot.send(f"отменил {issue_link(task)}{note}")

    def on_instruction(self, task: Task, text: str) -> None:
        if task.stage in (DRAFTING, AWAITING_POST):
            task.instructions.append(text)
            self.store.put(task)
            self.on_redo(task.key)
        elif task.stage == REVIEW:
            task.instructions.append(text)
            task.stage = WORKING
            self.store.put(task)
            issue = self.gh.issue(task.key)
            if issue is None:
                self._drop(task, f"{issue_link(task)} удалён, снимаю задачу")
                return
            self.start_work(task, issue, rework=True)
        else:
            self.bot.send(f"{issue_link(task)} сейчас в статусе {task.stage}, правка не применима")

    # --------------------------------------------------------- watcher

    def expire_gig_drafts(self, now: datetime | None = None) -> int:
        """Снимает неотправленные черновики откликов старше GIG_DRAFT_TTL одним сообщением."""
        now = now or datetime.now(timezone.utc)
        stale = []
        for task in self.store.by_stage(DRAFTING, AWAITING_POST):
            if task.kind != "gig":
                continue
            try:
                updated = datetime.fromisoformat(task.updated_at.replace("Z", "+00:00"))
            except ValueError:
                updated = now - GIG_DRAFT_TTL
            if now - updated >= GIG_DRAFT_TTL:
                stale.append(task)
        for task in stale:
            task.stage = DROPPED
            self.store.put(task)
        if stale:
            self.bot.send(f"🧹 снял {len(stale)} неотправленных черновиков откликов старше "
                          f"{int(GIG_DRAFT_TTL.total_seconds() // 3600)} ч")
        return len(stale)

    # ------------------------------------------------------------ auto mode

    def _auto_quota_left(self, now: datetime) -> int:
        day = int(now.strftime("%Y%m%d"))
        if self.store.stats.get("auto_day") != day:
            self.store.stats["auto_day"] = day
            self.store.stats["auto_offers_today"] = 0
            self.store.save()
        return self.cfg.auto_max_offers_per_day - self.store.stats.get("auto_offers_today", 0)

    def _busy(self, now: datetime) -> int:
        """Занятые места. Заказы ждут человека, а молчащие отклики не должны останавливать очередь."""
        return sum(task.kind == "issue" and not (task.stage == POSTED and _older(task.posted_at, SLOT_HOLD, now))
                   for task in self.store.by_stage(*ACTIVE_STAGES))

    def retry_drafts(self, now: datetime | None = None) -> None:
        """Сорвавшиеся черновики повторяет сам: в автоматическом режиме кнопку «ещё раз» никто не жмёт."""
        if not self.cfg.auto_mode:
            return
        now = now or datetime.now(timezone.utc)
        for task in self.store.by_stage(DRAFTING, AWAITING_POST):
            if task.kind != "issue" or not _older(task.updated_at, DRAFT_RETRY_AFTER, now):
                continue
            if task.stage == AWAITING_POST:
                # Не повторяем: GitHub мог принять комментарий, а ответ потеряться, выйдет дубль.
                self._drop(task, f"⚠️ {issue_link(task)}: ответ не отправился, снимаю задачу")
                continue
            issue = self.gh.issue(task.key)
            # Мейнтейнер уже говорит с нами — чужие заявки не повод замолчать.
            if issue is None or issue["state"] != "OPEN" or (task.draft_mode == "offer" and self._taken(issue)):
                self._drop(task, f"🔒 {issue_link(task)} закрыт или уже занят, снимаю задачу")
            else:
                self.write_draft(task, issue)

    def _taken(self, issue: dict[str, Any]) -> str:
        """Почему откликаться поздно, или пустая строка."""
        if issue["state"] != "OPEN":
            return "закрыт"
        if issue["assignees"]:
            return "уже назначен"
        if issue["open_prs"]:
            return f"уже есть открытый PR {issue['open_prs'][0]}"
        others = prompts.claimants(issue, self.cfg.github_user)
        return f"уже вызвались {', '.join(others)}" if others else ""

    def auto_pick(self, now: datetime | None = None) -> int:
        """Берёт новые задачи из очереди сканера (seen_issues.json). Возвращает, сколько взял."""
        if not self.cfg.auto_mode or not self.cfg.scan_repo:
            return 0
        now = now or datetime.now(timezone.utc)
        stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        if not self.store.auto_cursor:
            # Первый запуск: старые карточки не трогаем, берём только новые.
            self.store.auto_cursor = stamp
            self.store.save()
            return 0
        entries = self.gh.seen_entries(self.cfg.scan_repo, "seen_issues.json")
        fresh = sorted(
            ((v.get("at", ""), k) for k, v in entries.items()
             if v.get("status") == "offer" and str(v.get("at", "")) > self.store.auto_cursor
             and not _older(str(v.get("at", "")), QUEUE_TTL, now)),
        )
        taken = 0
        for at, key in fresh:
            if self._auto_quota_left(now) <= 0 or self._busy(now) >= self.cfg.auto_max_active:
                break  # курсор не двигаем: эти задачи возьмём, когда освободится место
            self.store.auto_cursor = at
            self.store.save()
            if self.auto_take(key):
                taken += 1
        return taken

    def auto_take(self, key: str) -> bool:
        """Берёт задачу без кнопок, если она безопасна для автоматического отклика."""
        if self.store.get(key):
            return False
        issue = self.gh.issue(key)
        if issue is None:
            return False
        label = f"{issue['repo']}#{issue['number']}"
        taken = self._taken(issue)
        if taken:
            log.info("Авто: %s %s, пропускаю", label, taken)
            return False
        policy = self.gh.ai_policy(issue["repo"])
        if policy:
            # В правилах репо есть про ИИ: автоматом не лезем, решает человек.
            log.info("Авто: в %s есть правила про ИИ, пропускаю", label)
            return False
        self.store.stats["auto_offers_today"] = self.store.stats.get("auto_offers_today", 0) + 1
        self.store.save()
        log.info("Авто: беру %s", label)
        self.on_take(key)
        return True

    def superteam_auto(self, now: datetime | None = None) -> int:
        """Сам отправляет заявки на проекты Superteam, где агентам разрешено. Возвращает число отправленных."""
        if self.superteam is None:
            return 0
        now = now or datetime.now(timezone.utc)
        day = int(now.strftime("%Y%m%d"))
        if self.store.stats.get("st_day") != day:
            self.store.stats["st_day"] = day
            self.store.stats["st_today"] = 0
            self.store.save()
        sent = 0
        for item in self.superteam.live_projects():
            if self.store.stats.get("st_today", 0) >= self.cfg.superteam_max_per_day:
                break
            key = f"st:{item.get('id')}"
            if not item.get("id") or not item.get("slug") or self.store.get(key):
                continue  # уже отправляли или решили не отправлять
            if gigs.off_topic(str(item.get("title") or ""), superteam_agent.skill_names(item)):
                continue
            detail = self.superteam.details(str(item["slug"]))
            task = Task(key=key, repo=gigs.PLATFORM_NAMES["st"], number=0, title=str(detail.get("title") or ""),
                        url=superteam_agent.listing_url(detail), kind="gig", stage=DROPPED)
            style = prompts.load_style(self.cfg.style_file)
            profile = prompts.load_style(self.cfg.gig_profile_file)
            try:
                data = self.gemini.json(prompts.superteam_system(style, profile),
                                        prompts.gig_prompt(superteam_agent.to_prompt_detail(detail), []))
            except GeminiError as exc:
                log.warning("Superteam: не написал заявку на %s: %s", task.url, exc)
                return sent  # Gemini недоступен: задачу не запоминаем, попробуем в следующий раз
            self._count_text()
            answers = data.get("answers") if isinstance(data.get("answers"), list) else []
            body, reason = superteam_agent.build_submission(detail, str(data.get("pitch") or ""), answers,
                                                            self.cfg.superteam_telegram)
            task.draft = clean_draft(str(data.get("pitch") or ""))
            if body is None:
                # Отказ запоминаем, чтобы не тратить Gemini на этот заказ каждые 5 минут.
                self.store.put(task)
                self.bot.send(f"✋ не отправил заявку на {issue_link(task)} · {esc(superteam_agent.budget(detail))}: {esc(reason)}"
                              f"\n<blockquote>{esc(task.draft)}</blockquote>\n<i>можешь дописать и отправить сам</i>")
                continue
            try:
                self.superteam.submit(body)
            except SuperteamAgentError as exc:
                if exc.status == 429:
                    log.warning("Superteam: лимит заявок, продолжу позже")
                    return sent
                self.store.put(task)  # отказ площадки не повторяем вслепую
                self.bot.send(f"❌ Superteam не принял заявку на {issue_link(task)}: <code>{esc(str(exc)[:300])}</code>")
                continue
            task.posted_at = utc_now()
            self.store.put(task)
            self.store.stats["st_today"] = self.store.stats.get("st_today", 0) + 1
            self.store.bump("st_auto_sent")
            sent += 1
            self.bot.send(f"📨 заявка на {issue_link(task)} · {esc(superteam_agent.budget(detail))} отправлена"
                          f"\n<blockquote>{esc(task.draft)}</blockquote>")
        return sent

    def watch(self) -> None:
        self.expire_gig_drafts()
        try:
            self.retry_drafts()
            self.auto_pick()
        except (GhError, TelegramError, ValueError) as exc:
            log.warning("Авто: очередь сканера не прочитана: %s", exc)
        try:
            self.superteam_auto()
        except (SuperteamAgentError, TelegramError) as exc:
            log.warning("Superteam: %s", exc)
        for task in self.store.by_stage(POSTED):
            try:
                self.check_task(task)
            except (GhError, TelegramError) as exc:
                log.warning("Проверка %s#%d не удалась: %s", task.repo, task.number, exc)

    def _drop(self, task: Task, text: str) -> None:
        task.stage = DROPPED
        self._cleanup(task)
        self.store.put(task)
        self.bot.send(text)

    def check_task(self, task: Task) -> None:
        issue = self.gh.issue(task.key)
        if issue is None or issue["state"] != "OPEN":
            self._drop(task, f"🔒 {issue_link(task)} закрыт, снимаю задачу")
            return
        me = self.cfg.github_user.lower()
        assignees = [a.lower() for a in issue["assignees"]]
        if me in assignees:
            self.on_consent(task, issue, "тебя назначили исполнителем")
            return
        if assignees:
            self._drop(task, f"❌ {issue_link(task)} назначили на {esc(', '.join(issue['assignees']))}, снимаю задачу")
            return

        author = issue["author"].lower()
        fresh = [
            c for c in issue["comments"]
            if c["id"] not in task.reported_comment_ids
            and c["created_at"] > task.posted_at
            and not c["is_bot"]
            and c["login"].lower() != me
            and (c["association"] in MAINTAINER_ROLES or c["login"].lower() == author)
        ]
        for comment in fresh:
            task.reported_comment_ids.append(comment["id"])
            self.store.put(task)
            try:
                result = self.gemini.json(
                    prompts.CONSENT_SYSTEM,
                    prompts.consent_prompt(self.cfg.github_user, task.draft, comment["login"], comment["body"]),
                )
                verdict, summary = result.get("verdict", "other"), str(result.get("summary", ""))
            except GeminiError as exc:
                log.warning("Не удалось классифицировать ответ: %s", exc)
                verdict, summary = "other", "не смог разобрать ответ"
            quote = f"<blockquote>{esc(comment['body'][:1500])}</blockquote>"
            who = f"<b>{esc(comment['login'])}</b> в {issue_link(task)}"

            if verdict == "approve":
                self.on_consent(task, issue, f"{comment['login']}: {summary}")
                return
            if verdict == "reject":
                self._drop(task, f"❌ {who} отказал: {esc(summary)}\n{quote}")
                return
            if verdict == "question":
                self.bot.send(f"❓ {who} спрашивает: {esc(summary)}\n{quote}")
                task.draft_mode, task.reply_to_comment, task.instructions = "reply", comment["body"], []
                self.write_draft(task, issue)
                return
            self.bot.send(f"💬 {who}: {esc(summary)}\n{quote}")

        posted = datetime.fromisoformat(task.posted_at.replace("Z", "+00:00"))
        if datetime.now(timezone.utc) - posted > timedelta(days=WATCH_GIVE_UP_DAYS):
            self._drop(task, f"⌛ по {issue_link(task)} нет ответа {WATCH_GIVE_UP_DAYS} дней, снимаю задачу")

    def on_consent(self, task: Task, issue: dict[str, Any], reason: str) -> None:
        task.stage = WORKING
        self.store.put(task)
        self.bot.send(f"🟢 согласие по {issue_link(task)}: {esc(reason)}\nначинаю работу")
        self.start_work(task, issue)

    # ------------------------------------------------------------ work

    def _offer_retry(self, task: Task, reason: str) -> None:
        msg_id = self.bot.send(
            f"⚠️ {issue_link(task)}: {esc(reason)}",
            keyboard([("🔁 ещё раз", f"work:{task.key}"), ("отказаться", f"drop:{task.key}")]),
        )
        task.message_ids.append(msg_id)
        self.store.put(task)

    def start_work(self, task: Task, issue: dict[str, Any], rework: bool = False) -> None:
        try:
            path = Path(task.workdir) if task.workdir else None
            if not rework or path is None or not path.exists():
                task.branch = task.branch or f"bounty/{task.number}-{workspace.slugify(task.title)}"
                path, task.base_sha = workspace.prepare(self.cfg.work_dir, task.repo, issue["default_branch"], task.branch)
                task.workdir = str(path)
                self.store.put(task)
                rework = False
            current = workspace.diff(path, task.base_sha)[1] if rework else ""
            prompt = coder.task_prompt(issue, task.instructions if rework else [], current)
            result = self.claude.solve(path, prompt)
            workspace.commit_all(path, result["commit_message"], self.cfg.github_user, self.gh.noreply_email())
            stat, patch = workspace.diff(path, task.base_sha)
        except (workspace.GitError, coder.CoderError, GhError) as exc:
            log.warning("Работа над %s#%d не удалась: %s", task.repo, task.number, exc)
            self._offer_retry(task, f"не получилось: {str(exc)[:400]}")
            return
        if not patch.strip():
            self._offer_retry(task, "изменений нет")
            return
        task.summary, task.commit_message = result["summary"], result["commit_message"]
        task.instructions = []
        task.stage = REVIEW
        self.store.put(task)
        self.send_review(task, stat, patch)
        if self.cfg.auto_mode:
            self.on_pr(task.key)

    def send_review(self, task: Task, stat: str, patch: str) -> None:
        if self.cfg.auto_mode:
            text = "\n\n".join([
                f"🧩 <b>код готов: {issue_link(task)}</b>, открываю PR",
                f"<blockquote>{esc(task.summary)}</blockquote>",
                f"<pre>{esc(stat[-1500:])}</pre>",
            ])
            task.message_ids.append(self.bot.send(text))
            task.message_ids.append(self.bot.send_document(
                f"{task.repo.replace('/', '__')}-{task.number}.patch", patch.encode("utf-8"),
                caption=f"diff для {issue_link(task)}"))
            self.store.put(task)
            return
        text = "\n\n".join([
            f"🧩 <b>готово: {issue_link(task)}</b>",
            f"<blockquote>{esc(task.summary)}</blockquote>",
            f"<pre>{esc(stat[-1500:])}</pre>",
            ("" if self.cfg.clean_workdirs else f"📁 <code>{esc(task.workdir)}</code>\n")
            + "код писал claude без запуска команд: прогони тесты сам перед PR (diff ниже)",
            "<i>ответь на это сообщение, чтобы доработать</i>",
        ])
        msg_id = self.bot.send(text, keyboard([("🚀 открыть PR", f"pr:{task.key}"), ("🗑 отказаться", f"drop:{task.key}")]))
        task.message_ids.append(msg_id)
        doc_id = self.bot.send_document(f"{task.repo.replace('/', '__')}-{task.number}.patch", patch.encode("utf-8"),
                                        caption=f"diff для {issue_link(task)}")
        task.message_ids.append(doc_id)
        self.store.put(task)

    def on_work(self, key: str) -> None:
        task = self.store.get(key)
        if not task or task.stage != WORKING:
            self.bot.send("эта задача уже не в работе")
            return
        issue = self.gh.issue(key)
        if issue is None or issue["state"] != "OPEN":
            self._drop(task, f"🔒 {issue_link(task)} закрыт или удалён, снимаю задачу")
            return
        # Если раньше уже был удачный результат — дорабатываем его, а не начинаем заново.
        self.start_work(task, issue, rework=bool(task.summary))

    def on_pr(self, key: str) -> None:
        task = self.store.get(key)
        if not task or task.stage != REVIEW:
            self.bot.send("эта задача не ждёт PR")
            return
        issue = self.gh.issue(key)
        if issue is None or issue["state"] != "OPEN":
            self._drop(task, f"🔒 {issue_link(task)} закрыт или удалён, PR не открываю")
            return
        path = Path(task.workdir)
        if not task.workdir or not (path / ".git").exists():
            # На сервере без диска клон пропадает при перезапуске: код придётся написать заново.
            task.stage = WORKING
            task.summary = ""
            self._offer_retry(task, "рабочая копия пропала после перезапуска сервера, claude напишет код заново")
            return
        try:
            fork = self.gh.fork(task.repo)
            workspace.push(path, fork, task.branch)
            stat, _ = workspace.diff(path, task.base_sha)
            try:
                meta = self.gemini.json(prompts.pr_system(prompts.load_style(self.cfg.style_file)),
                                        prompts.pr_prompt(issue, task.summary, stat))
                self._count_text()
            except GeminiError as exc:
                log.warning("Описание PR не сгенерировано: %s", exc)
                meta = {}
            title = str(meta.get("title") or task.commit_message)
            body = str(meta.get("body") or task.summary).strip() + f"\n\ncloses #{task.number}"
            if prompts.is_algora(issue):
                body += f"\n/claim #{task.number}"
            url = self.gh.create_pr(task.repo, f"{fork.split('/')[0]}:{task.branch}", issue["default_branch"], title, body)
        except (GhError, workspace.GitError) as exc:
            msg_id = self.bot.send(f"⚠️ PR не открылся: <code>{esc(str(exc)[:500])}</code>",
                                   keyboard([("🔁 ещё раз", f"pr:{task.key}"), ("🗑 отказаться", f"drop:{task.key}")]))
            task.message_ids.append(msg_id)
            self.store.put(task)
            return
        task.pr_url = url
        task.stage = PR_OPENED
        self._cleanup(task)
        self.store.put(task)
        self.bot.send(f'🚀 <a href="{esc(url)}">PR открыт</a> для {issue_link(task)}')

    def on_status(self) -> None:
        active = [t for t in self.store.tasks.values() if t.stage in ACTIVE_STAGES]
        if not active:
            self.bot.send("активных задач нет")
            return
        self.bot.send("\n".join(f"• {issue_link(t)} — {t.stage}" for t in active))


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S", stream=sys.stdout)
    try:
        cfg = AgentConfig.from_env()
    except ConfigError as exc:
        log.error("Ошибка конфигурации: %s", exc)
        return 1
    claude = coder.ClaudeCoder(cfg.claude_bin, cfg.claude_model, cfg.coder_timeout)
    if not claude.available():
        log.error("Не найден %s: установи Claude Code CLI или укажи путь в CLAUDE_BIN", cfg.claude_bin)
        return 1
    if cfg.port:
        # Порт открываем сразу: Render ждёт его, пока агент восстанавливает состояние.
        keepalive.start_server(cfg.port)
        if cfg.public_url:
            keepalive.start_self_ping(cfg.public_url)
    cfg.work_dir.mkdir(parents=True, exist_ok=True)
    gist: GistState | None = None
    try:
        gh = GitHub(cfg.github_user)
        if cfg.state_gist:
            gist = GistState(gh, cfg.state_file)
            gist.restore()
            gist.start()

            def on_term(signum: int, frame: Any) -> None:
                raise KeyboardInterrupt

            # Render останавливает сервис через SIGTERM: успеваем сохранить состояние.
            signal.signal(signal.SIGTERM, on_term)
        # Тексты: Gemini, а если он недоступен (регион, квота) — Claude без инструментов.
        texts = Writer(Gemini(cfg.gemini_api_key, cfg.gemini_model, cfg.gemini_proxy),
                       ClaudeWriter(cfg.claude_bin, cfg.claude_writer_model))
        app = App(cfg, Bot(cfg.tg_bot_token, cfg.tg_chat_id), texts, gh, TaskStore(cfg.state_file), claude)
        app.run_forever()
    except AccountMismatch as exc:
        log.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        log.info("Остановлено")
    finally:
        if gist is not None:
            try:
                gist.push()
            except Exception as exc:  # noqa: BLE001
                log.warning("Не удалось сохранить состояние в gist при остановке: %s", exc)
    return 0


if __name__ == "__main__":
    sys.exit(main())
