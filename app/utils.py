"""Shared utility helpers for the MedCover application."""

import re
import unicodedata
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
from typing import Any, TypeVar
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from flask import abort, flash, redirect, request, url_for
from flask_login import current_user
from jinja2.utils import urlize
from markupsafe import Markup
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.orm.exc import StaleDataError
from werkzeug.wrappers import Response

from app.extensions import db
from app.models.audit import AuditLogEntry
from app.models.event import Event
from app.models.settings import get_settings
from app.models.user import EventTimeFormat

T = TypeVar("T")
E = TypeVar("E")

# ── Timezone ──────────────────────────────────────────────────────────────────

_DEFAULT_TZ = "Europe/Prague"


def get_app_tz() -> ZoneInfo:
    """Return the application timezone from AppSettings.

    Falls back to Europe/Prague when settings are unavailable (e.g. during
    initial setup before the DB is seeded, or in CLI commands).
    """
    try:
        settings = get_settings()
        if settings and settings.timezone:
            return ZoneInfo(settings.timezone)
    except Exception:  # noqa: BLE001
        pass
    return ZoneInfo(_DEFAULT_TZ)


def local_day_start_utc(value: str, *, next_day: bool = False) -> datetime:
    """Start of the app-local day ``value`` (``YYYY-MM-DD``) as a UTC-aware datetime.

    ``next_day=True`` gives the start of the following local day: the exclusive
    upper bound for an inclusive "to" date. The day is added to the calendar
    date before the zone is attached, so DST days span 23 or 25 hours.
    Raises ValueError for a malformed or out-of-range date.
    """
    try:
        day = datetime.strptime(value, "%Y-%m-%d").date()
        if next_day:
            day += timedelta(days=1)
        return datetime(day.year, day.month, day.day, tzinfo=get_app_tz()).astimezone(timezone.utc)
    except OverflowError as exc:
        raise ValueError(f"Date out of range: {value}") from exc


def local_day_start_utc_or_none(value: str, *, next_day: bool = False) -> datetime | None:
    """Like local_day_start_utc, but None for a blank or invalid ``value``."""
    if not value:
        return None
    try:
        return local_day_start_utc(value, next_day=next_day)
    except ValueError:
        return None


# ── Czech date/number formatting ─────────────────────────────────────────────

CZECH_DAY_ABBR = ["po", "út", "st", "čt", "pá", "so", "ne"]


def to_local(dt: datetime) -> datetime:
    """Convert a (naive = UTC) datetime to the app timezone."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(get_app_tz())


def cznum(value: object, decimals: int = 1, strip: bool = False) -> str:
    """Format a number using Czech locale: comma as decimal separator.

    strip=True removes trailing zeros after the decimal point
    (e.g. 2.0 → '2', 2.5 → '2,5').
    """
    try:
        formatted = f"{float(value):.{decimals}f}"  # type: ignore[arg-type]
    except TypeError, ValueError:
        return "—"
    if strip:
        formatted = formatted.rstrip("0").rstrip(".")
    return formatted.replace(".", ",")


def format_event_time(event: Event, fmt: int) -> str:
    """Format an event's time window (without the start date) in the user's format.

    START_DURATION: ``čt 20:00 (5,5 h)``
    START_END:      ``čt 20:00–01:30``; an event spanning 24 h or more in elapsed
                    or local wall-clock time gets the end's weekday and date
                    so it can't be misread as a shorter
                    one: ``čt 20:00 – so 23.05. 08:00``.
    Unknown values fall back to START_DURATION.
    """
    ls, le = to_local(event.start_datetime), to_local(event.end_datetime)
    head = f"{CZECH_DAY_ABBR[ls.weekday()]} {ls:%H:%M}"
    if fmt != EventTimeFormat.START_END:
        return f"{head} ({cznum(event.scheduled_hours, strip=True)} h)"
    # Spring DST can make a full local day shorter than 24 elapsed hours.
    local_span = le.replace(tzinfo=None) - ls.replace(tzinfo=None)
    if event.end_datetime - event.start_datetime < timedelta(days=1) and local_span < timedelta(days=1):
        return f"{head}–{le:%H:%M}"
    return f"{head} – {CZECH_DAY_ABBR[le.weekday()]} {le:%d.%m. %H:%M}"


# ── Czech locale-aware sorting ────────────────────────────────────────────────

# Collation name for ORDER BY on user-visible text columns (MSSQL Czech sort order).
CS_COLLATION: str = "Czech_100_CI_AS_SC_UTF8"

# Collation for case- and accent-insensitive text search ("skoleni" finds "Školení").
# Not Czech_100_CI_AI: it treats š/ř/č/ž as distinct letters, not accented s/r/c/z.
SEARCH_COLLATION: str = "Latin1_General_100_CI_AI_SC_UTF8"


def order_by_nulls_last(expr: Any, *, descending: bool = False) -> tuple[Any, Any]:
    # T-SQL has no NULLS LAST; SQLAlchemy's mssql dialect emits .nulls_last()
    # verbatim and the server rejects it. Emulate by prefixing with a
    # 0/1 null-flag key so NULLs sort after non-NULLs in both directions.
    null_flag = sa.case((expr.is_(None), 1), else_=0)
    direction = expr.desc() if descending else expr.asc()
    return null_flag, direction


# Czech alphabet in correct order including digraph 'ch'.
_CS_ALPHABET: list[str] = [
    "a",
    "á",
    "b",
    "c",
    "č",
    "d",
    "ď",
    "e",
    "é",
    "ě",
    "f",
    "g",
    "h",
    "ch",
    "i",
    "í",
    "j",
    "k",
    "l",
    "m",
    "n",
    "ň",
    "o",
    "ó",
    "p",
    "q",
    "r",
    "ř",
    "s",
    "š",
    "t",
    "ť",
    "u",
    "ú",
    "ů",
    "v",
    "w",
    "x",
    "y",
    "ý",
    "z",
    "ž",
]
_CS_RANK: dict[str, int] = {ch: i for i, ch in enumerate(_CS_ALPHABET)}
_CS_FALLBACK = len(_CS_ALPHABET)


def czech_sort_key(text: str) -> list[int]:
    """Return a sort-key list for Czech locale-aware string comparison.

    Handles the 'ch' digraph (sorts between 'h' and 'i') and all standard
    Czech diacritic letters.  Use as the ``key=`` argument for Python-level
    sorts that cannot be pushed to the database.

    Example::

        users.sort(key=lambda u: czech_sort_key(u.name))
    """
    s = text.lower()
    result: list[int] = []
    i = 0
    while i < len(s):
        if s[i] == "c" and i + 1 < len(s) and s[i + 1] == "h":
            result.append(_CS_RANK["ch"])
            i += 2
        else:
            result.append(_CS_RANK.get(s[i], _CS_FALLBACK + ord(s[i])))
            i += 1
    return result


def safe_next(next_url: str | None, fallback: str | None = None) -> str:
    """Return *next_url* only if it is a same-origin relative path.

    Only accepts paths starting with a single slash, without backslashes
    or control characters. Falls back to *fallback* if provided,
    otherwise to the main dashboard.

    Use this **everywhere** the app redirects to a user-supplied URL.
    """
    _fallback = fallback or url_for("main.dashboard")
    if (
        not next_url
        or not next_url.startswith("/")
        or next_url.startswith("//")
        or "\\" in next_url
        or any(ord(char) < 32 or ord(char) == 127 for char in next_url)
    ):
        return _fallback
    return next_url


def external_url_for(endpoint: str, **values: object) -> str:
    """Build an absolute URL for *endpoint*, honouring the configured ``app_base_url``.

    When ``AppSettings.app_base_url`` is set (e.g. ``https://medcoverdev.spidermila.site``),
    that base is prepended to the path generated by Flask's ``url_for``.  This ensures that
    links in e-mails (password reset, invitations, activation notices) point to the
    publicly accessible address even when the app runs behind a reverse proxy.

    Falls back to Flask's built-in ``_external=True`` behaviour when no base URL is
    configured so that local / test environments still produce valid links.
    """
    try:
        base: str | None = get_settings().app_base_url
    except Exception:
        base = None

    path = url_for(endpoint, **values)  # type: ignore[arg-type]
    if base:
        return base.rstrip("/") + path
    return url_for(endpoint, _external=True, **values)  # type: ignore[arg-type]


def diff_changes(before: dict, after: dict) -> dict:
    """Return {field: [old_val, new_val]} for fields whose values changed.

    Compares using string representation so None and '' differences are caught.
    Only includes fields that actually changed — fields with identical values
    before and after are omitted.

    Example:
        before = {"name": "Old", "desc": None}
        after  = {"name": "New", "desc": None}
        → {"name": ["Old", "New"]}
    """
    all_keys = set(list(before.keys()) + list(after.keys()))
    return {k: [before.get(k), after.get(k)] for k in sorted(all_keys) if str(before.get(k)) != str(after.get(k))}


def audit(
    action: str,
    entity_type: str,
    entity_id: str | int,
    summary: str,
    changes: dict | None = None,
    event_id: int | None = None,
) -> None:
    """Append an ``AuditLogEntry`` for the current user to the active DB session.

    *event_id* puts an entry on another entity in that event's change log;
    entries on an ``Event`` itself get it automatically.

    The caller is responsible for committing. Use within a transaction so that
    the audit row is rolled back together with the business change on failure.
    """
    entry = AuditLogEntry(
        actor_id=current_user.id,
        action_type=action,
        entity_type=entity_type,
        entity_id=str(entity_id),
        summary=summary,
        changes_json=changes,
    )
    if event_id is not None:  # an explicit None would bypass the column default
        entry.event_id = event_id
    db.session.add(entry)


def get_or_404(model: type[T], pk: object) -> T:
    """Fetch *model* by primary key; abort 404 if missing.

    Standard idiom for view functions to resolve a URL parameter to an entity.
    """
    obj = db.session.get(model, pk)
    if obj is None:
        abort(404)
    return obj  # type: ignore[return-value]


def require_permission(*codes: str) -> None:
    """Abort 403 unless the current user holds at least one of *codes*.

    Call inline at the top of view functions that already use ``@login_required``.
    """
    if not current_user.has_any_permission(*codes):
        abort(403)


def bind_form_version(entity: object, form_value: str | None) -> None:
    """Set the ORM committed-value snapshot for ``entity.version`` to the form-submitted integer.

    Uses ``set_committed_value`` so the attribute is NOT marked dirty — SQLAlchemy
    uses the value only in the WHERE clause of the next UPDATE, not in the SET clause.
    This must be called after ``check_version_conflict`` passes and before mutating
    the entity, so the ORM safety net uses the user-seen version in its staleness check.
    """
    try:
        parsed = int(form_value or 0)
    except TypeError, ValueError:
        parsed = 0
    set_committed_value(entity, "version", parsed)


def commit_or_stale(redirect_url: str) -> Response | None:
    """Commit the current session; on StaleDataError roll back and redirect with a flash.

    Returns None on success, or a redirect Response when the commit detected a
    concurrent modification. Callers must return the Response immediately when non-None.

    Only ``StaleDataError`` is caught — every other exception propagates.
    """
    try:
        db.session.commit()
        return None
    except StaleDataError:
        db.session.rollback()
        flash("Záznam byl mezitím změněn, načtěte stránku znovu.", "danger")
        return redirect(redirect_url)


def check_version_conflict(obj: object, form_value: str | None) -> bool:
    """Return True if the form's submitted version doesn't match ``obj.version``.

    Used for optimistic-locking edit forms — caller flashes
    the record-modified message and re-renders the form when this returns True.
    """
    try:
        submitted = int(form_value or 0)
    except TypeError, ValueError:
        submitted = 0
    current = getattr(obj, "version", None)
    return current is not None and submitted != current


def parse_enum(enum_class: type[E], value: object, default: E | None = None) -> E | None:
    """Coerce *value* to *enum_class*; return *default* on failure."""
    if value is None:
        return default
    try:
        return enum_class(value)  # type: ignore[call-arg]
    except ValueError, KeyError:
        return default


# ── Pagination ────────────────────────────────────────────────────────────────

# Upper bound for ?page=: an unbounded value makes the computed OFFSET overflow the
# driver's bigint parameter, which raises a 500 and poisons the pooled connection.
# A million pages is far beyond any realistic data volume.
MAX_PAGE = 1_000_000


def page_arg() -> int:
    """Return the 1-based ?page= query argument, clamped to [1, MAX_PAGE].

    Missing or non-integer values fall back to 1.
    """
    return max(1, min(request.args.get("page", 1, type=int), MAX_PAGE))


def last_page_redirect(page: int, pages: int) -> Response | None:
    """Redirect a past-the-end ?page= to the last page, keeping every other query arg.

    A stale link, or a filter that now matches fewer rows, would otherwise render an
    empty list with no pager. Returns None when *page* is in range.
    """
    if page <= max(1, pages):
        return None
    # Rebuilt from the current path rather than url_for(): query keys such as
    # _anchor or _method would otherwise be read as url_for's own arguments.
    args = request.args.copy()
    args.pop("page", None)
    if pages > 1:
        args["page"] = str(pages)
    qs = urlencode(list(args.items(multi=True)))
    return redirect(f"{request.path}?{qs}" if qs else request.path)


# ── Date-range quick-fill buttons ─────────────────────────────────────────────


def quick_date_ranges() -> list[tuple[str, str, str]]:
    """Return (label, from_date_iso, to_date_iso) tuples for quick-fill buttons.

    Used by the date-range report and debriefing manage page.
    """
    today = date.today()
    tm_from = today.replace(day=1)
    tm_to = today.replace(day=monthrange(today.year, today.month)[1])
    lm_year, lm_month = (today.year - 1, 12) if today.month == 1 else (today.year, today.month - 1)
    lm_from = date(lm_year, lm_month, 1)
    lm_to = date(lm_year, lm_month, monthrange(lm_year, lm_month)[1])
    ty_from = date(today.year, 1, 1)
    ty_to = date(today.year, 12, 31)
    return [
        ("Tento měsíc", tm_from.isoformat(), tm_to.isoformat()),
        ("Minulý měsíc", lm_from.isoformat(), lm_to.isoformat()),
        ("Od začátku roku", ty_from.isoformat(), today.isoformat()),
        ("Celý rok", ty_from.isoformat(), ty_to.isoformat()),
    ]


def name_initials(name: str | None) -> str:
    """Initials of the first and last word of a name; "?" when nothing usable."""
    words = (name or "").split()
    picked = words[:1] + words[-1:] if len(words) > 1 else words
    initials = ""
    for word in picked:
        first = next((ch for ch in word if ch.isalnum()), "")
        initials += first.upper()
    return initials or "?"


def ascii_digits(text: str) -> str:
    """Replace every Unicode decimal digit (e.g. full-width "９") with its ASCII digit; other characters stay."""
    return "".join(str(unicodedata.decimal(ch)) if ch.isdecimal() else ch for ch in text)


def tel_href(phone: str | None) -> str:
    """Dialable form of a phone number (digits and at most one leading "+"); "" when it has no digit.

    Any Unicode decimal digit becomes its ASCII digit, so no digit is dropped.
    """
    digits = "".join(ch for ch in ascii_digits(phone or "") if ch in "0123456789")
    dialable = f"+{digits}" if (phone or "").lstrip().startswith("+") else digits
    return dialable if any(ch.isdigit() for ch in dialable) else ""


# ── Phone and e-mail validators, normalizers and linkers ─────────────────────────────────────────────


# Czech numbers have nine national digits. Other international numbers may vary in length.
PHONE_RE_VALIDATE = re.compile(r"[0-9]{9}|(?:\+|00)(?:420[0-9]{9}|(?!420)[1-9][0-9]{9,14})")
# Prefer the full international candidate. Stop at a separate local number or
# opening time, even when the first digit of the hour would fit the length limit.
_PHONE_SPACE = r"[ \u00a0]"
_LOCAL_PHONE = rf"[0-9](?:{_PHONE_SPACE}*[0-9]){{8}}"
_INTL_PREFIX = rf"(?:\+|0{_PHONE_SPACE}*0)"
_NEXT_NUMBER_OR_TIME = rf"(?:{_LOCAL_PHONE}(?!\w)|00[0-9]{{10,15}}(?!\w)|[0-9]{{1,2}}:[0-9]{{2}})"
_INTL_END = rf"(?:(?!{_PHONE_SPACE}+[0-9])|(?={_PHONE_SPACE}+{_NEXT_NUMBER_OR_TIME}))(?![\w:]|-[0-9])"
PHONE_RE_SEARCH = re.compile(
    rf"(?<![\w+])(?<![0-9]-)(?:"
    rf"{_INTL_PREFIX}{_PHONE_SPACE}*[1-9](?:{_PHONE_SPACE}*[0-9]){{9,14}}?{_INTL_END}"
    rf"|{_LOCAL_PHONE}(?!\w|-[0-9])"
    # Consume an unsupported international number as a unit so its suffix
    # cannot be rediscovered as a standalone national number.
    rf"|(?P<unsupported>{_INTL_PREFIX}{_PHONE_SPACE}*[0-9]+(?:[ \u00a0-]+[0-9]+)*))"
)
# Email: basic structural check — local@domain.tld
EMAIL_RE_VALIDATE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def normalize_phone(raw: str) -> str:
    """Submitted phone with surrounding whitespace removed and Unicode digits as ASCII.

    Numbers saved before validation became ASCII-only may hold e.g. full-width digits;
    converting them here lets such a profile be saved again unchanged.
    """
    return ascii_digits(raw.strip())


def add_tel_links(text: str) -> Markup:
    """Link phone numbers in plain text, preserving their displayed formatting."""
    parts = []
    previous_end = 0
    for match in PHONE_RE_SEARCH.finditer(text):
        if match.lastgroup == "unsupported":
            continue
        phone = match.group()
        target = tel_href(phone)
        if not PHONE_RE_VALIDATE.fullmatch(target):
            continue
        parts.append(text[previous_end : match.start()])
        parts.append(Markup('<a href="tel:{}">{}</a>').format(target, phone))
        previous_end = match.end()

    parts.append(text[previous_end:])
    return Markup("").join(parts)


def link_contacts(text: str) -> Markup:
    """Link web URLs and emails with urlize, then link phones in the remaining text."""
    parts = []
    end = 0
    for word in re.finditer(r"\S+", text):
        linked = urlize(word.group(), target="_blank", rel="noopener noreferrer")
        if "<a " not in linked:
            continue
        parts.append(add_tel_links(text[end : word.start()]))
        parts.append(Markup(linked))
        end = word.end()
    parts.append(add_tel_links(text[end:]))
    return Markup("").join(parts)
