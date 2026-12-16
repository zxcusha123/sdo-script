#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
sdo_bot.py — помощник для прохождения курса в СДО на базе Playwright + LLM.

Как работает:
  1. Открывает Chromium с постоянным профилем (сессия/куки сохраняются).
  2. Вы вручную логинитесь и открываете нужный урок, затем жмёте Enter в консоли.
  3. Бот в цикле анализирует страницу:
       - заданий нет  -> пауза 16–22 с -> кнопка «Далее» (по ключевым словам, иначе спрашивает LLM);
       - задания есть -> собирает поля/списки/радио/чекбоксы/кнопки, отправляет LLM,
                         получает JSON с действиями и выполняет их.
  4. Если страница не меняется несколько шагов подряд — делает паузу и в итоге
     отдаёт управление вам (капча, видео, сложный вопрос и т.п.).

Запуск:  python sdo_bot.py
Остановка: Ctrl+C
"""

import hashlib
import json
import os
import random
import re
import sys
import time
from urllib.parse import urlsplit

import httpx
from openai import OpenAI
from playwright.sync_api import sync_playwright

# =====================================================================
#                              НАСТРОЙКИ
# =====================================================================

# --- LLM (любой OpenAI-совместимый endpoint) ---------------------------
# Примеры (раскомментируйте нужное или задайте переменные окружения):
#   OpenRouter:       https://openrouter.ai/api/v1
#   Google AI Studio: https://generativelanguage.googleapis.com/v1beta/openai/
#   Ollama (локально): http://localhost:11434/v1   (api_key можно любой, например "ollama")
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "http://localhost:11434/v1")
LLM_API_KEY = os.getenv("LLM_API_KEY", "ollama")
LLM_MODEL = os.getenv("LLM_MODEL", "qwen2.5:14b-instruct")
LLM_TEMPERATURE = 0.1
LLM_TIMEOUT = 120          # секунд на один запрос
LLM_RETRIES = 3            # повторы при сетевой ошибке / лимитах
LLM_USE_JSON_MODE = True   # пробовать response_format=json_object (при ошибке отключится само)

# --- Браузер -----------------------------------------------------------
USER_DATA_DIR = os.getenv("SDO_PROFILE_DIR", os.path.join(os.path.expanduser("~"), ".sdo_bot_profile"))
START_URL = os.getenv("SDO_START_URL", "")   # можно оставить пустым — откроете страницу вручную
HEADLESS = False                             # для СДО лучше видимое окно

# --- Тайминги (секунды) ------------------------------------------------
IDLE_PAGE_MIN = 16         # пауза на странице без заданий
IDLE_PAGE_MAX = 22
ACTION_DELAY_MIN = 0.6     # задержка между отдельными действиями
ACTION_DELAY_MAX = 1.8
AFTER_CLICK_MIN = 1.5      # ожидание после клика «проверить/далее»
AFTER_CLICK_MAX = 3.5
LOOP_DELAY_MIN = 1.0       # пауза между итерациями основного цикла
LOOP_DELAY_MAX = 2.5

# --- Анти-залипание ----------------------------------------------------
STUCK_THRESHOLD = 4        # столько шагов подряд без изменений страницы = «зависли»
STUCK_PAUSE = 45           # пауза при зависании
MAX_STUCK_PAUSES = 3       # после стольких пауз подряд просим вмешаться вручную
MAX_STEPS = 500            # общий предохранитель

# --- Размеры данных для LLM -------------------------------------------
MAX_TEXT_CHARS = 6000      # текст страницы
MAX_CONTEXT_CHARS = 600    # контекст одного элемента
MAX_PROMPT_CHARS = 24000   # итоговый размер данных страницы в запросе
MAX_CLICKABLES = 60

# --- Ключевые слова кнопок навигации ----------------------------------
NEXT_KEYWORDS = [
    "далее", "следующ", "продолжить", "продолжение", "завершить", "закончить",
    "к следующему", "перейти", "next", "continue", "finish", "proceed",
]
BAD_KEYWORDS = ["назад", "предыдущ", "prev", "back", "отмена", "cancel", "выйти", "logout", "закрыть"]

# Тексты-заглушки в <select>
PLACEHOLDER_RE = re.compile(
    r"^\s*[-—–_.…\s]*$|выберит|выбрать|select|choose|—\s*выб|--+|\.{3}|не выбран|please",
    re.IGNORECASE,
)

# =====================================================================
#                              ЛОГИ
# =====================================================================


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def rsleep(a: float, b: float) -> None:
    time.sleep(random.uniform(a, b))


# =====================================================================
#                      JS: СБОР ЭЛЕМЕНТОВ СТРАНИЦЫ
# =====================================================================

COLLECT_JS = r"""
(prefix) => {
  document.querySelectorAll('[data-bot-id]').forEach(e => e.removeAttribute('data-bot-id'));
  const clean = t => (t || '').replace(/\s+/g, ' ').trim();
  const vis = el => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0';
  };
  const visChoice = el => vis(el) || (el.labels && [...el.labels].some(vis)) || vis(el.parentElement);
  let n = 0;
  const tag = el => { const id = prefix + (++n); el.setAttribute('data-bot-id', id); return id; };
  const MAXCTX = __MAXCTX__;

  // Контекст: текст ближайшего родителя (textContent — не зависит от визуального обрезания)
  const ctx = el => {
    let p = el.parentElement, best = '';
    for (let i = 0; i < 6 && p; i++, p = p.parentElement) {
      const c = p.cloneNode(true);
      c.querySelectorAll('select').forEach(s => s.replaceWith('[СПИСОК]'));
      c.querySelectorAll('input:not([type=radio]):not([type=checkbox]),textarea').forEach(s => s.replaceWith('[ПОЛЕ]'));
      c.querySelectorAll('script,style').forEach(s => s.remove());
      const t = clean(c.textContent);
      if (t.length) best = t;
      if (t.length >= 60) break;
    }
    return best.slice(0, MAXCTX);
  };
  const labelOf = el => {
    let t = '';
    if (el.labels && el.labels.length) t = [...el.labels].map(l => clean(l.textContent)).join(' ');
    if (!t && el.getAttribute('aria-label')) t = el.getAttribute('aria-label');
    if (!t && el.nextSibling) t = clean(el.nextSibling.textContent || '');
    if (!t && el.parentElement) t = clean(el.parentElement.textContent);
    return t.slice(0, 300);
  };

  const out = { inputs: [], selects: [], choices: [], clickables: [] };

  // Текстовые поля
  document.querySelectorAll('input, textarea').forEach(el => {
    const type = (el.type || 'text').toLowerCase();
    if (['hidden', 'submit', 'button', 'image', 'reset', 'file', 'radio', 'checkbox'].includes(type)) return;
    if (!vis(el) || el.disabled || el.readOnly) return;
    const labels = el.labels ? [...el.labels].map(l => clean(l.textContent)).join(' ') : '';
    const hint = [type, el.name, el.id, el.placeholder, el.getAttribute('aria-label'), labels].join(' ');
    if (type === 'email' || type === 'search' ||
        /поиск|search|e-?mail|newsletter|subscribe|рассылк|подпис/i.test(hint)) return;
    out.inputs.push({
      id: tag(el), type, name: el.name || '', placeholder: el.placeholder || '',
      value: (el.value || '').slice(0, 200), context: ctx(el),
    });
  });

  // Выпадающие списки
  document.querySelectorAll('select').forEach(el => {
    if (!vis(el) || el.disabled) return;
    out.selects.push({
      id: tag(el), name: el.name || '', context: ctx(el),
      options: [...el.options].map(o => ({
        value: o.value, text: clean(o.textContent), disabled: o.disabled, selected: o.selected,
      })),
    });
  });

  // Радио и чекбоксы
  document.querySelectorAll('input[type=radio], input[type=checkbox]').forEach(el => {
    if (!visChoice(el) || el.disabled) return;
    out.choices.push({
      id: tag(el), type: el.type, name: el.name || '', checked: el.checked,
      label: labelOf(el), context: ctx(el),
    });
  });

  // Кликабельные элементы
  const seen = new Set();
  document.querySelectorAll(
    'button, a[href], [role="button"], input[type=submit], input[type=button], label'
  ).forEach(el => {
    if (out.clickables.length >= __MAXCLICK__) return;
    if (el.tagName === 'LABEL' && el.control) return;      // метки радио/чекбоксов уже учтены
    if (!vis(el) || el.disabled || el.getAttribute('aria-disabled') === 'true') return;
    const text = clean(el.innerText || el.value || el.getAttribute('aria-label') || el.title || '').slice(0, 120);
    if (!text || seen.has(text + el.tagName)) return;
    seen.add(text + el.tagName);
    out.clickables.push({ id: tag(el), tag: el.tagName.toLowerCase(), text });
  });

  out.text = clean(document.body ? document.body.innerText : '');
  return out;
}
"""


# =====================================================================
#                          СБОР СТРАНИЦЫ
# =====================================================================


def collect_page(page) -> dict:
    """Собирает данные со всех фреймов, ставит data-bot-id вида f<N>_<M>."""
    frames = []
    merged = {"inputs": [], "selects": [], "choices": [], "clickables": [], "text": ""}
    js = COLLECT_JS.replace("__MAXCTX__", str(MAX_CONTEXT_CHARS)).replace("__MAXCLICK__", str(MAX_CLICKABLES))
    for fr in page.frames:
        try:
            if fr.is_detached():
                continue
            idx = len(frames)
            part = fr.evaluate(js, f"f{idx}_")
        except Exception:
            continue
        frames.append(fr)
        for k in ("inputs", "selects", "choices", "clickables"):
            merged[k].extend(part.get(k, []))
        if part.get("text"):
            merged["text"] += " " + part["text"]
    merged["text"] = merged["text"].strip()[:MAX_TEXT_CHARS]
    merged["frames"] = frames
    merged["tasks"] = len(merged["inputs"]) + len(merged["selects"]) + len(merged["choices"])
    return merged


def page_signature(page, data: dict) -> str:
    # URL + начало текста + состояние полей (чтобы ввод/выбор считался изменением)
    state = json.dumps(
        [
            [i["value"] for i in data["inputs"]],
            [[o["selected"] for o in s["options"]] for s in data["selects"]],
            [c["checked"] for c in data["choices"]],
        ],
        ensure_ascii=False,
    )
    raw = f"{page.url}|{data['text'][:500]}|{state}"
    return hashlib.md5(raw.encode("utf-8", "ignore")).hexdigest()


# =====================================================================
#                               LLM
# =====================================================================

_local_endpoint = urlsplit(LLM_BASE_URL).hostname in {"localhost", "127.0.0.1", "::1"}
_http_client = httpx.Client(trust_env=not _local_endpoint, timeout=LLM_TIMEOUT)
_client = OpenAI(
    api_key=LLM_API_KEY,
    base_url=LLM_BASE_URL,
    timeout=LLM_TIMEOUT,
    http_client=_http_client,
)
_json_mode = LLM_USE_JSON_MODE

SYSTEM_PROMPT = """Ты помощник, который решает тесты и задания в системе дистанционного обучения.
Тебе дают данные страницы: текст, поля ввода, выпадающие списки (с вариантами), радио/чекбоксы и кнопки.
Каждый элемент имеет уникальный "id". Ответь СТРОГО одним JSON-объектом, без пояснений и без markdown:
{
  "actions": [
    {"type": "fill",   "id": "<id поля>",  "value": "<текст>"},
    {"type": "select", "id": "<id списка>", "value": "<точный текст или value варианта>"},
    {"type": "click",  "id": "<id радио/чекбокса/кнопки>"}
  ],
  "comment": "<кратко, что делаешь>"
}
Правила:
- Используй только id из присланных данных. Не выдумывай id.
- Для select выбирай реальный вариант, а не заглушку вроде «Выберите опцию».
- Если несколько select относятся к разным формулировкам (задание на соответствие), верни действие select для каждого незаполненного списка. Сопоставь context списка с его options и укажи точный текст или value варианта.
- Для вопроса с одним ответом отмечай один радио-вариант; для множественного выбора — все верные чекбоксы.
- Сначала ответы (fill/select/click по радио и чекбоксам), затем ОДНО нажатие на кнопку проверки/отправки/перехода.
- Если страница без заданий — нажми кнопку перехода дальше (Далее/Продолжить/Завершить).
- Если действовать нечем или нужна капча/ручное действие — верни {"actions": [], "comment": "..."}.
"""


def strip_think(text: str) -> str:
    return re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE)


def extract_json(raw: str):
    """Достаёт JSON-объект из ответа модели: убирает ```json, мусор вокруг, <think>."""
    if not raw:
        return None
    s = strip_think(raw)
    s = re.sub(r"```(?:json)?", "", s, flags=re.IGNORECASE).strip()
    try:
        obj = json.loads(s)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    # Перебор сбалансированных {...} с учётом строк
    for start in [m.start() for m in re.finditer(r"\{", s)]:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(s)):
            ch = s[i]
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(s[start:i + 1])
                        if isinstance(obj, dict):
                            return obj
                    except Exception:
                        pass
                    break
    return None


def ask_llm(payload: dict, note: str = ""):
    """Отправляет данные страницы в LLM, возвращает dict с ключом actions или None."""
    global _json_mode
    data_json = json.dumps(payload, ensure_ascii=False)
    if len(data_json) > MAX_PROMPT_CHARS:
        data_json = data_json[:MAX_PROMPT_CHARS] + "...[обрезано]"
    user_msg = (note + "\n" if note else "") + "ДАННЫЕ СТРАНИЦЫ:\n" + data_json

    for attempt in range(1, LLM_RETRIES + 1):
        try:
            kwargs = dict(
                model=LLM_MODEL,
                temperature=LLM_TEMPERATURE,
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": user_msg},
                ],
            )
            if _json_mode:
                kwargs["response_format"] = {"type": "json_object"}
            resp = _client.chat.completions.create(**kwargs)
            raw = resp.choices[0].message.content or ""
            obj = extract_json(raw)
            if obj is None:
                log(f"LLM: не удалось разобрать JSON (попытка {attempt}). Ответ: {raw[:200]!r}")
                time.sleep(2)
                continue
            if not isinstance(obj.get("actions"), list):
                obj["actions"] = []
            return obj
        except Exception as e:
            msg = str(e)
            if _json_mode and ("response_format" in msg or "json" in msg.lower()) and "429" not in msg:
                log("Провайдер не поддерживает JSON-режим — отключаю response_format.")
                _json_mode = False
                continue
            wait = 5 * attempt
            if "429" in msg or "rate" in msg.lower() or "quota" in msg.lower():
                wait = 20 * attempt
                log(f"LLM: лимит запросов, жду {wait} с…")
            else:
                log(f"LLM: ошибка {type(e).__name__}: {msg[:200]} — повтор через {wait} с")
            time.sleep(wait)
    return None


# =====================================================================
#                         ДЕЙСТВИЯ PLAYWRIGHT
# =====================================================================


def locate(state: dict, bid: str):
    m = re.match(r"f(\d+)_\d+$", str(bid))
    if not m:
        return None
    idx = int(m.group(1))
    frames = state["frames"]
    if idx >= len(frames):
        return None
    return frames[idx].locator(f'[data-bot-id="{bid}"]').first


def do_fill(page, loc, value: str) -> bool:
    try:
        loc.scroll_into_view_if_needed(timeout=3000)
        loc.fill(str(value), timeout=5000)
        return True
    except Exception:
        try:  # запасной путь для кастомных полей
            loc.click(timeout=3000)
            page.keyboard.press("Control+A")
            page.keyboard.type(str(value), delay=random.randint(20, 60))
            return True
        except Exception as e:
            log(f"  fill не удался: {str(e)[:120]}")
            return False


def do_select(loc, wanted: str) -> bool:
    try:
        options = loc.evaluate(
            r"el => [...el.options].map(o => ({value: o.value, "
            r"label: (o.textContent || '').replace(/\s+/g, ' ').trim(), disabled: o.disabled}))"
        )
    except Exception as e:
        log(f"  select: не прочитал options: {str(e)[:120]}")
        return False

    w = str(wanted).strip()
    wl = w.lower()
    cands = [
        lambda o: o["label"] == w or o["value"] == w,
        lambda o: o["label"].lower() == wl or o["value"].lower() == wl,
        lambda o: o["label"].lower().startswith(wl) or (wl and wl.startswith(o["label"].lower()) and o["label"]),
        lambda o: wl in o["label"].lower() and wl,
    ]
    for rule in cands:
        for i, o in enumerate(options):
            try:
                ok = rule(o)
            except Exception:
                ok = False
            if not ok:
                continue
            if o["disabled"] or o["value"] == "" or PLACEHOLDER_RE.search(o["label"]):
                log(f"  select: вариант {o['label']!r} — заглушка/недоступен, пропускаю")
                continue
            try:
                loc.select_option(index=i, timeout=5000)
                return True
            except Exception as e:
                log(f"  select_option ошибка: {str(e)[:120]}")
                return False
    log(f"  select: подходящий вариант для {w!r} не найден")
    return False


def do_click(loc) -> bool:
    try:
        info = loc.evaluate("el => ({type: el.type || '', checked: !!el.checked})")
        if info["type"] == "checkbox" and info["checked"]:
            return True  # уже отмечен — повторный клик снял бы галочку
        if info["type"] == "radio" and info["checked"]:
            return True
    except Exception:
        pass
    try:
        loc.scroll_into_view_if_needed(timeout=3000)
    except Exception:
        pass
    for fn in (
        lambda: loc.click(timeout=5000),
        lambda: loc.click(timeout=3000, force=True),
        lambda: loc.evaluate("el => el.click()"),
    ):
        try:
            fn()
            return True
        except Exception:
            continue
    log("  click не удался всеми способами")
    return False


def execute_actions(page, state: dict, actions: list) -> int:
    """Сначала ввод/выбор/радио/чекбоксы, затем ОДНА кнопка (последняя из «кнопочных»)."""
    kind_by_id = {}
    for c in state["choices"]:
        kind_by_id[c["id"]] = "choice"
    for c in state["clickables"]:
        kind_by_id[c["id"]] = "button"

    first, buttons = [], []
    for a in actions:
        if not isinstance(a, dict):
            continue
        t, bid = a.get("type"), str(a.get("id", ""))
        if t in ("fill", "select"):
            first.append(a)
        elif t in ("click", "check"):
            (buttons if kind_by_id.get(bid) == "button" else first).append(a)

    done = 0
    selected_ids = {
        s["id"]
        for s in state["selects"]
        if any(
            o["selected"]
            and not o["disabled"]
            and o["value"] != ""
            and not PLACEHOLDER_RE.search(o["text"])
            for o in s["options"]
        )
    }
    for a in first:
        loc = locate(state, a.get("id", ""))
        if loc is None:
            log(f"  неизвестный id: {a.get('id')!r}")
            continue
        try:
            t = a["type"]
            if t == "fill":
                ok = do_fill(page, loc, a.get("value", ""))
            elif t == "select":
                ok = do_select(loc, a.get("value", ""))
                if ok:
                    selected_ids.add(str(a.get("id", "")))
            else:
                ok = do_click(loc)
            log(f"  {t} {a.get('id')} -> {'ok' if ok else 'FAIL'}")
            done += int(ok)
        except Exception as e:
            log(f"  ошибка действия {a}: {str(e)[:120]}")
        rsleep(ACTION_DELAY_MIN, ACTION_DELAY_MAX)

    if buttons:
        unanswered = [s["id"] for s in state["selects"] if s["id"] not in selected_ids]
        if unanswered:
            log(f"  кнопку проверки не нажимаю: {len(unanswered)} списков остались без ответа")
            return done
        a = buttons[-1]  # одна кнопка отправки/перехода, последняя в списке
        loc = locate(state, a.get("id", ""))
        if loc is not None:
            try:
                ok = do_click(loc)
                log(f"  click(кнопка) {a.get('id')} -> {'ok' if ok else 'FAIL'}")
                done += int(ok)
            except Exception as e:
                log(f"  ошибка клика по кнопке: {str(e)[:120]}")
            rsleep(AFTER_CLICK_MIN, AFTER_CLICK_MAX)
    return done


def find_next_button(state: dict):
    """Ищет кнопку/ссылку перехода по ключевым словам, возвращает id или None."""
    best = None
    for c in state["clickables"]:
        txt = c["text"].lower()
        if any(b in txt for b in BAD_KEYWORDS):
            continue
        for rank, kw in enumerate(NEXT_KEYWORDS):
            if kw in txt:
                if best is None or rank < best[0]:
                    best = (rank, c["id"], c["text"])
                break
    return best


# =====================================================================
#                           ОСНОВНОЙ ЦИКЛ
# =====================================================================


def pick_page(ctx):
    pages = [p for p in ctx.pages if not p.is_closed()]
    return pages[-1] if pages else ctx.new_page()


def wait_ready(page):
    try:
        page.wait_for_load_state("domcontentloaded", timeout=10000)
    except Exception:
        pass
    try:
        page.wait_for_load_state("networkidle", timeout=4000)
    except Exception:
        pass


def llm_payload(state: dict, with_tasks: bool) -> dict:
    p = {"text": state["text"], "clickables": state["clickables"]}
    if with_tasks:
        p.update(inputs=state["inputs"], selects=state["selects"], choices=state["choices"])
    return p


def main():
    log(f"Модель: {LLM_MODEL} | endpoint: {LLM_BASE_URL}")
    log(f"Профиль браузера: {USER_DATA_DIR}")

    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            USER_DATA_DIR,
            headless=HEADLESS,
            viewport=None,
            args=["--start-maximized"],
        )
        ctx.on("page", lambda p: p.on("dialog", lambda d: _safe_accept(d)))
        for p in ctx.pages:
            p.on("dialog", lambda d: _safe_accept(d))

        page = pick_page(ctx)
        if START_URL:
            try:
                page.goto(START_URL, timeout=60000)
            except Exception as e:
                log(f"Не удалось открыть START_URL: {e}")

        input("\n>>> Войдите в СДО, откройте нужный урок и нажмите Enter здесь… ")

        last_sig, same, stuck_pauses, step = None, 0, 0, 0
        last_actions_note = ""

        try:
            while step < MAX_STEPS:
                step += 1
                try:
                    page = pick_page(ctx)
                    page.bring_to_front()
                    wait_ready(page)
                    state = collect_page(page)
                    sig = page_signature(page, state)

                    if sig == last_sig:
                        same += 1
                    else:
                        same, stuck_pauses, last_actions_note = 0, 0, ""
                    last_sig = sig

                    log(f"Шаг {step} | заданий: {state['tasks']} | без изменений: {same} | {page.url[:80]}")

                    # ---- анти-залипание ----
                    if same >= STUCK_THRESHOLD:
                        stuck_pauses += 1
                        log(f"Страница не меняется {same} шагов. Пауза {STUCK_PAUSE} с ({stuck_pauses}/{MAX_STUCK_PAUSES}).")
                        if stuck_pauses >= MAX_STUCK_PAUSES:
                            input(">>> Нужна ваша помощь (капча/видео/сложный вопрос). "
                                  "Решите вручную и нажмите Enter, чтобы продолжить… ")
                            stuck_pauses = 0
                        else:
                            time.sleep(STUCK_PAUSE)
                        same = 0
                        continue

                    # ---- страница без заданий ----
                    if state["tasks"] == 0:
                        if same == 0:
                            pause = random.uniform(IDLE_PAGE_MIN, IDLE_PAGE_MAX)
                            log(f"Заданий нет — выдерживаю паузу {pause:.0f} с")
                            time.sleep(pause)
                            state = collect_page(page)  # страница могла дозагрузиться
                            if state["tasks"] > 0:
                                continue
                        nxt = find_next_button(state)
                        if nxt:
                            log(f"Кнопка перехода по ключевому слову: {nxt[2]!r}")
                            loc = locate(state, nxt[1])
                            if loc is not None:
                                do_click(loc)
                                rsleep(AFTER_CLICK_MIN, AFTER_CLICK_MAX)
                        else:
                            log("Кнопка не найдена по ключевым словам — спрашиваю LLM")
                            res = ask_llm(llm_payload(state, False), last_actions_note)
                            if res and res["actions"]:
                                log(f"LLM: {res.get('comment', '')}")
                                execute_actions(page, state, res["actions"])
                            else:
                                log("LLM не предложила действий.")
                        rsleep(LOOP_DELAY_MIN, LOOP_DELAY_MAX)
                        continue

                    # ---- страница с заданиями ----
                    note = ""
                    if same > 0:
                        note = (f"ВНИМАНИЕ: предыдущая попытка не изменила страницу ({same} раз). "
                                f"Раньше пробовали: {last_actions_note}. Измени ответы или нажми другую кнопку.")
                    res = ask_llm(llm_payload(state, True), note)
                    if not res or not res["actions"]:
                        log("LLM не вернула действий (ошибка JSON или нужна ручная помощь).")
                        same += 1
                        rsleep(LOOP_DELAY_MIN, LOOP_DELAY_MAX)
                        continue

                    log(f"LLM: {res.get('comment', '')} | действий: {len(res['actions'])}")
                    last_actions_note = json.dumps(res["actions"], ensure_ascii=False)[:500]
                    execute_actions(page, state, res["actions"])
                    rsleep(LOOP_DELAY_MIN, LOOP_DELAY_MAX)

                except KeyboardInterrupt:
                    raise
                except Exception as e:
                    log(f"Ошибка на шаге {step}: {type(e).__name__}: {str(e)[:200]}")
                    same += 1
                    time.sleep(3)
        except KeyboardInterrupt:
            log("Остановлено пользователем.")
        finally:
            try:
                ctx.close()
            except Exception:
                pass


def _safe_accept(dialog):
    try:
        dialog.accept()
    except Exception:
        pass


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
