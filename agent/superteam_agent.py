"""Официальный Agent API Superteam Earn: автозаявки на проекты, где площадка разрешила агентов.

Контракт снят с исходников SuperteamDAO/earn (src/pages/api/agents/*) 2026-12-20, публичной
документации у площадки сейчас нет:
- POST /api/agents {"name"} -> {"apiKey", "claimCode", ...} — регистрация агента, один раз руками;
- GET  /api/agents/listings/live?type=project&take=50 — только AGENT_ALLOWED / AGENT_ONLY;
- GET  /api/agents/listings/details/<slug>;
- POST /api/agents/submissions/create {"listingId", "otherInfo", "eligibilityAnswers", "ask", "telegram"}.
Авторизация: "Authorization: Bearer <apiKey>". Лимит площадки — 60 заявок в час на агента.
Отклонённую или помеченную спамом заявку изменить нельзя, поэтому отправляем только полные.
"""

from __future__ import annotations

import re
from typing import Any

import requests

from agent.gigs import MAX_DESCRIPTION, PLATFORM_NAMES, SUPERTEAM_WEB, TIMEOUT, html_to_text

API = "https://earn.superteam.fun/api/agents"
# Модель ставит [заглушку], когда факта нет в профиле: такую заявку автоматически не шлём.
PLACEHOLDER_RE = re.compile(r"\[[^\]\n]{2,}\]")


class SuperteamAgentError(Exception):
    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


class SuperteamAgent:
    def __init__(self, api_key: str, session: requests.Session | None = None) -> None:
        self._headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json",
                         "User-Agent": "bounty-hunter-agent"}
        self._session = session or requests.Session()

    def _req(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            resp = self._session.request(method, f"{API}{path}", headers=self._headers, timeout=TIMEOUT, **kwargs)
        except requests.RequestException as exc:
            raise SuperteamAgentError(f"{path}: {type(exc).__name__}") from exc
        if resp.status_code != 200:
            try:
                body = resp.json()
                detail = body.get("message") or body.get("error") or ""
            except ValueError:
                detail = resp.text[:200]
            raise SuperteamAgentError(f"{path}: HTTP {resp.status_code} {detail}".strip(), resp.status_code)
        try:
            return resp.json()
        except ValueError as exc:
            raise SuperteamAgentError(f"{path}: ответ не JSON") from exc

    def live_projects(self) -> list[dict[str, Any]]:
        data = self._req("GET", "/listings/live", params={"type": "project", "take": 50})
        return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []

    def details(self, slug: str) -> dict[str, Any]:
        data = self._req("GET", f"/listings/details/{slug}")
        if not isinstance(data, dict):
            raise SuperteamAgentError(f"{slug}: неожиданный ответ")
        return data

    def submit(self, body: dict[str, Any]) -> dict[str, Any]:
        data = self._req("POST", "/submissions/create", json=body)
        return data if isinstance(data, dict) else {}


def skill_names(detail: dict[str, Any]) -> tuple[str, ...]:
    names: list[str] = []
    for item in detail.get("skills") or []:
        if isinstance(item, dict):
            names += [str(item.get("skills") or ""), *(str(s) for s in item.get("subskills") or [])]
    return tuple(n for n in names if n)


def questions(detail: dict[str, Any]) -> list[dict[str, Any]]:
    return [q for q in detail.get("eligibility") or [] if isinstance(q, dict) and q.get("question")]


def budget(detail: dict[str, Any]) -> str:
    token = str(detail.get("token") or "")
    if detail.get("compensationType") == "range":
        return f"{detail.get('minRewardAsk')}–{detail.get('maxRewardAsk')} {token}".strip()
    if detail.get("compensationType") == "variable":
        return "по договорённости"
    return f"{detail.get('rewardAmount') or ''} {token}".strip()


def to_prompt_detail(detail: dict[str, Any]) -> dict[str, Any]:
    """Карточка заказа в том виде, который ждёт prompts.gig_prompt."""
    return {
        "platform": PLATFORM_NAMES["st"],
        "title": str(detail.get("title") or ""),
        "budget": budget(detail),
        "skills": list(skill_names(detail)),
        "description": html_to_text(str(detail.get("description") or ""))[:MAX_DESCRIPTION],
        "requirements": html_to_text(str(detail.get("requirements") or ""))[:1500],
        "questions": [str(q["question"]) for q in questions(detail)],
    }


def listing_url(detail: dict[str, Any]) -> str:
    return f"{SUPERTEAM_WEB}/{detail.get('slug') or ''}"


def pick_ask(detail: dict[str, Any]) -> float | None:
    """Сколько просить. None — цена фиксирована, просить не нужно. ValueError — назвать цену может только человек."""
    ctype = detail.get("compensationType")
    if ctype == "fixed":
        return None
    if ctype == "range":
        lo, hi = detail.get("minRewardAsk"), detail.get("maxRewardAsk")
        if isinstance(lo, (int, float)) and isinstance(hi, (int, float)) and 0 < lo <= hi:
            return float(round((lo + hi) / 2))  # середина вилки: не демпинг и не потолок
    raise ValueError("цену по договорённости бот не называет")


def build_submission(detail: dict[str, Any], pitch: str, answers: list[Any], telegram: str) -> tuple[dict[str, Any] | None, str]:
    """(тело заявки, "") или (None, почему автоматически не отправляем)."""
    pitch = (pitch or "").strip()
    if not pitch:
        return None, "пустой текст заявки"
    if PLACEHOLDER_RE.search(pitch):
        return None, "в тексте есть [пропуски]: не хватает фактов в gig_profile.md"
    qs = questions(detail)
    if len(answers) != len(qs):
        return None, f"ответов {len(answers)}, а вопросов {len(qs)}"
    pairs = []
    for q, raw in zip(qs, answers):
        answer = str(raw or "").strip()
        if not answer and not q.get("optional"):
            return None, f"нет ответа на вопрос «{q['question'][:80]}»"
        if PLACEHOLDER_RE.search(answer):
            return None, f"на вопрос «{q['question'][:80]}» нужен ответ от тебя"
        if answer and (q.get("isLink") or q.get("type") == "link") and not re.match(r"https?://\S+$", answer):
            return None, f"на вопрос «{q['question'][:80]}» нужна ссылка"
        pairs.append({"question": str(q["question"]), "answer": answer})
    try:
        ask = pick_ask(detail)
    except ValueError as exc:
        return None, str(exc)
    body: dict[str, Any] = {"listingId": detail["id"], "otherInfo": pitch, "telegram": telegram,
                            "eligibilityAnswers": pairs}
    if ask is not None:
        body["ask"] = ask
    return body, ""
