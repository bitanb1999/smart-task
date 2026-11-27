"""The "AI" step, kept behind two plain functions so it can be swapped.

    parse_task_text(text: str, today: datetime.date) -> dict
        Returns {"title": str, "description": str,
                 "due_date": "YYYY-MM-DD" | None,
                 "recurrence": "daily"|"weekly"|"monthly"|"yearly" | None,
                 "priority": "low"|"medium"|"high"}

    break_down_task(task: Task) -> list[dict]
        Returns a list of subtask dicts with the same keys as above.

Version 1 is rule-based (datetime + string methods + regex). Setting
TASK_PARSER=llm swaps parse_task_text for parse_task_text_llm, which calls
Groq (key starts with gsk_) or Claude (key starts with sk-ant-). Whatever either one returns is treated as untrusted: the view runs it
through TaskSerializer before anything is saved.
"""
import calendar
import datetime
import json
import re

from django.conf import settings


class LLMUnavailable(Exception):
    """The LLM parser was selected but no LLM_API_KEY is configured."""


# --------------------------------------------------------------------------
# Rule-based parser (version 1)
# --------------------------------------------------------------------------

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MONTHS = {
    name: i
    for i, names in enumerate(
        [None, ("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"),
         ("may",), ("jun", "june"), ("jul", "july"), ("aug", "august"),
         ("sep", "sept", "september"), ("oct", "october"), ("nov", "november"),
         ("dec", "december")]
    )
    if names
    for name in names
}
WEEKDAY_RE = "|".join(WEEKDAYS)
MONTH_RE = "|".join(sorted(MONTHS, key=len, reverse=True))
PREP = r"(?:\b(?:on|by|before|due|for|from|starting)\s+)?"
ORD = r"(\d{1,2})(?:st|nd|rd|th)"

LEAD_INS = re.compile(
    r"^(?:please\s+)?(?:can you\s+)?(?:remind me to|remind me|i need to|i have to|i must|"
    r"i should|i want to|don'?t forget to|do not forget to|remember to|todo:?|to-do:?|task:?)\s+",
    re.IGNORECASE,
)
TRAILING_JUNK = re.compile(
    r"(?:[\s,;:\-]+|\s+\b(?:on|by|at|in|of|the|every|each|due|before|for|and|from|starting)\b)+$",
    re.IGNORECASE,
)


def _add_months(day, months):
    month_index = day.month - 1 + months
    year, month = day.year + month_index // 12, month_index % 12 + 1
    return datetime.date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def _next_day_of_month(day_number, today):
    """Next date (today or later) whose day-of-month is day_number.
    Months that lack the day (e.g. the 31st) are skipped."""
    if not 1 <= day_number <= 31:
        return None
    for offset in range(0, 13):
        first = _add_months(today.replace(day=1), offset)
        if day_number <= calendar.monthrange(first.year, first.month)[1]:
            candidate = first.replace(day=day_number)
            if candidate >= today:
                return candidate
    return None


def _next_weekday(name, today, strictly_after=False):
    ahead = (WEEKDAYS.index(name.lower()) - today.weekday()) % 7
    if ahead == 0 and strictly_after:
        ahead = 7
    return today + datetime.timedelta(days=ahead)


def _month_day(month_name, day_number, today):
    month = MONTHS[month_name.lower()]
    for year in (today.year, today.year + 1):
        if day_number <= calendar.monthrange(year, month)[1]:
            candidate = datetime.date(year, month, day_number)
            if candidate >= today:
                return candidate
    return None


def parse_task_text(text, today):
    if not isinstance(text, str) or not text.strip():
        raise ValueError("text must be a non-empty string")

    original = " ".join(text.split())
    work = original
    found = {"due": None, "recurrence": None, "priority": "medium", "due_set": False}

    def set_due(value):
        if not found["due_set"]:
            found["due"], found["due_set"] = value, True

    # Each rule: (regex, handler(match)). A matched phrase is cut out of the
    # title. Order matters: specific phrases before general ones.
    rules = [
        # "on the 1st of every month"
        ("recur", PREP + r"(?:the\s+)?" + ORD + r"\s+(?:day\s+)?of\s+(?:every|each)\s+month\b",
         lambda m: (found.update(recurrence="monthly"),
                    set_due(_next_day_of_month(int(m.group(1)), today)))),
        # "every month on the 15th"
        ("recur", r"\b(?:every|each)\s+month\s+on\s+(?:the\s+)?" + ORD,
         lambda m: (found.update(recurrence="monthly"),
                    set_due(_next_day_of_month(int(m.group(1)), today)))),
        # "every friday" / "every monday"
        ("recur", r"\b(?:every|each)\s+(" + WEEKDAY_RE + r")s?\b",
         lambda m: (found.update(recurrence="weekly"), set_due(_next_weekday(m.group(1), today)))),
        ("recur", r"\b(?:every\s+day|each\s+day|daily|every\s+morning|every\s+evening|every\s+night)\b",
         lambda m: (found.update(recurrence="daily"), set_due(today))),
        ("recur", r"\b(?:every|each)\s+week\b|\bweekly\b", lambda m: found.update(recurrence="weekly")),
        ("recur", r"\b(?:every|each)\s+month\b|\bmonthly\b", lambda m: found.update(recurrence="monthly")),
        ("recur", r"\b(?:every|each)\s+year\b|\byearly\b|\bannually\b",
         lambda m: found.update(recurrence="yearly")),
        # Explicit ISO date. Passed through as-is, even if impossible: the
        # serializer is the one that decides whether it is a real date.
        ("date", PREP + r"\b(\d{4}-\d{2}-\d{2})\b", lambda m: set_due(m.group(1))),
        ("date", PREP + r"\bday after tomorrow\b", lambda m: set_due(today + datetime.timedelta(days=2))),
        ("date", PREP + r"\btomorrow\b", lambda m: set_due(today + datetime.timedelta(days=1))),
        ("date", PREP + r"\b(?:today|tonight|this evening)\b", lambda m: set_due(today)),
        ("date", PREP + r"\bnext\s+week\b", lambda m: set_due(today + datetime.timedelta(days=7))),
        ("date", PREP + r"\bnext\s+month\b", lambda m: set_due(_add_months(today, 1))),
        ("date", PREP + r"\bin\s+(\d{1,3})\s+(day|week)s?\b",
         lambda m: set_due(today + datetime.timedelta(
             days=int(m.group(1)) * (7 if m.group(2).lower() == "week" else 1)))),
        ("date", PREP + r"\bnext\s+(" + WEEKDAY_RE + r")\b",
         lambda m: set_due(_next_weekday(m.group(1), today, strictly_after=True))),
        ("date", PREP + r"\b(?:this\s+)?(" + WEEKDAY_RE + r")\b",
         lambda m: set_due(_next_weekday(m.group(1), today))),
        # "Dec 25", "December 25th"
        ("date", PREP + r"\b(" + MONTH_RE + r")\.?\s+" + r"(\d{1,2})(?:st|nd|rd|th)?\b",
         lambda m: set_due(_month_day(m.group(1), int(m.group(2)), today))),
        # "25th of December", "25 december"
        ("date", PREP + r"(?:the\s+)?(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?(" + MONTH_RE + r")\b",
         lambda m: set_due(_month_day(m.group(2), int(m.group(1)), today))),
        # bare ordinal: "on the 15th"
        ("date", PREP + r"(?:the\s+)?\b" + ORD + r"\b",
         lambda m: set_due(_next_day_of_month(int(m.group(1)), today))),
        # priority words
        ("priority", r"\b(?:urgent(?:ly)?|asap|critical|high[\s-]priority|important)\b[!:]*",
         lambda m: found.update(priority="high")),
        ("priority", r"\b(?:low[\s-]priority|no rush|whenever|someday|eventually)\b",
         lambda m: found.update(priority="low")),
    ]

    for kind, pattern, handler in rules:
        if kind == "date" and found["due_set"]:
            continue
        match = re.search(pattern, work, re.IGNORECASE)
        if not match:
            continue
        handler(match)
        work = (work[: match.start()] + " " + work[match.end():]).strip()

    title = LEAD_INS.sub("", " ".join(work.split()))
    previous = None
    while previous != title:
        previous = title
        title = TRAILING_JUNK.sub("", title).strip()
        title = re.sub(r"^(?:to|and|,)\s+", "", title, flags=re.IGNORECASE)
    title = title[:1].upper() + title[1:]

    due = found["due"]
    return {
        "title": title[:200],
        "description": original,
        "due_date": due.isoformat() if isinstance(due, datetime.date) else due,
        "recurrence": found["recurrence"],
        "priority": found["priority"],
    }


# --------------------------------------------------------------------------
# Rule-based breakdown
# --------------------------------------------------------------------------

SPLIT_RE = re.compile(r"\s*(?:,|;|&|\band then\b|\bthen\b|\band\b)\s*", re.IGNORECASE)
TEMPLATES = [
    (re.compile(r"\b(?:plan|organi[sz]e|arrange)\b", re.I),
     ["Decide the goals for: {t}", "List everything needed for: {t}", "Book and schedule: {t}"]),
    (re.compile(r"\b(?:write|draft|prepare|create)\b", re.I),
     ["Outline: {t}", "Write a first draft: {t}", "Review and finalise: {t}"]),
    (re.compile(r"\b(?:buy|shop|order|purchase)\b", re.I),
     ["Decide what to get: {t}", "Compare options: {t}", "Complete purchase: {t}"]),
    (re.compile(r"\b(?:pay|renew|file|submit)\b", re.I),
     ["Gather details and documents: {t}", "Do it: {t}", "Save the confirmation: {t}"]),
]
DEFAULT_TEMPLATE = ["Prepare: {t}", "Do: {t}", "Check it is done: {t}"]


def break_down_task(task):
    title = task.title.strip().rstrip(".")
    parts = [p.strip(" .") for p in SPLIT_RE.split(title) if p and p.strip(" .")]

    if len(parts) >= 2:
        titles = [p[:1].upper() + p[1:] for p in parts]
    else:
        template = next((tpl for rx, tpl in TEMPLATES if rx.search(title)), DEFAULT_TEMPLATE)
        lowered = title[:1].lower() + title[1:]
        titles = [line.format(t=lowered) for line in template]

    return [
        {
            "title": sub_title[:200],
            "description": f"Step {i} of {len(titles)} for task #{task.id}: {task.title}",
            "priority": task.priority,
            "due_date": task.due_date.isoformat() if task.due_date else None,
        }
        for i, sub_title in enumerate(titles, start=1)
    ]


# --------------------------------------------------------------------------
# Optional LLM parser (same signature as parse_task_text)
# --------------------------------------------------------------------------

DEFAULT_MODELS = {"groq": "openai/gpt-oss-120b", "anthropic": "claude-opus-5-5"}
LLM_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "description": {"type": "string"},
        "due_date": {"type": ["string", "null"], "description": "YYYY-MM-DD or null"},
        "recurrence": {"type": ["string", "null"],
                       "enum": ["daily", "weekly", "monthly", "yearly", None]},
        "priority": {"type": "string", "enum": ["low", "medium", "high"]},
    },
    "required": ["title", "description", "due_date", "recurrence", "priority"],
    "additionalProperties": False,
}


def _system_prompt(today):
    return (
        "You turn a to-do written in plain English into a task. "
        f"Today is {today.isoformat()} ({today.strftime('%A')}). "
        "Reply with only a JSON object with exactly these keys: "
        "title (a short imperative phrase without the date words), "
        "description (the user's original text), "
        "due_date (the next matching date as YYYY-MM-DD, or null), "
        "recurrence (daily, weekly, monthly or yearly if it repeats, else null), "
        "priority (high only if the text signals urgency, low if it says no rush, else medium)."
    )


def llm_provider():
    if settings.LLM_PROVIDER:
        return settings.LLM_PROVIDER
    return "anthropic" if (settings.LLM_API_KEY or "").startswith("sk-ant-") else "groq"


def _parse_with_groq(text, today, model):
    # Groq's API is OpenAI-compatible; plain HTTP keeps this dependency-free.
    import urllib.request

    payload = {
        "model": model,
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": _system_prompt(today)},
            {"role": "user", "content": text},
        ],
    }
    request = urllib.request.Request(
        "https://api.groq.com/openai/v1/chat/completions",
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {settings.LLM_API_KEY}",
            "Content-Type": "application/json",
            "User-Agent": "smart-tasks/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        body = json.load(response)
    return json.loads(body["choices"][0]["message"]["content"])


def _parse_with_anthropic(text, today, model):
    import anthropic  # optional dependency: pip install anthropic

    client = anthropic.Anthropic(api_key=settings.LLM_API_KEY, timeout=30.0, max_retries=1)
    response = client.beta.messages.create(
        model=model,
        max_tokens=1024,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": LLM_SCHEMA}},
        system=_system_prompt(today),
        messages=[{"role": "user", "content": text}],
    )
    if response.stop_reason != "end_turn":
        raise RuntimeError(f"LLM stopped early: {response.stop_reason}")
    return json.loads(next(block.text for block in response.content if block.type == "text"))


def parse_task_text_llm(text, today):
    """Same signature and return shape as parse_task_text. Any error it raises
    becomes a 502; whatever it returns is validated by TaskSerializer."""
    provider = llm_provider()
    model = settings.LLM_MODEL or DEFAULT_MODELS[provider]
    if provider == "anthropic":
        return _parse_with_anthropic(text, today, model)
    return _parse_with_groq(text, today, model)


def get_task_parser():
    """Pick the parser from settings. Raises LLMUnavailable (-> 503) when
    the LLM parser is selected but no key is configured."""
    if settings.TASK_PARSER == "llm":
        if not settings.LLM_API_KEY:
            raise LLMUnavailable("LLM_API_KEY is not set")
        return parse_task_text_llm
    return parse_task_text
