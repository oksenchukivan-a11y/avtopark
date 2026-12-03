"""Годинник «Рейсу»: увесь відлік часу — за київським часом, а не за годинником сервера.

Жива вада 03.12: сервер живе за UTC, а день рейсу бот рахував за Києвом. Каса, здана після 22:00 за UTC (у Києві вже
наступний день), записувалась не в той день; «рейс минулого дня» і зведення рахувались зі зсувом. Системний пояс
сервера чіпати не можна (там інші служби), тому пояс задається тут. Інший пояс — змінною REYS_TZ.

Час зберігається, як і раніше, без позначки поясу («2026-12-03T22:19:00») — тепер це завжди київський час."""
import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    TZ = ZoneInfo(os.environ.get("REYS_TZ", "Europe/Kyiv"))
except (ZoneInfoNotFoundError, ValueError):
    TZ = ZoneInfo("Europe/Kyiv")


def now() -> datetime:
    """Зараз за київським часом, без позначки поясу — щоб порівнюватись із тим, що вже лежить у базі."""
    return datetime.now(TZ).replace(tzinfo=None)


def today():
    return now().date()


def stamp() -> str:
    return now().isoformat(timespec="seconds")


def to_utc(ts) -> str:
    """Збережений (київський) час → UTC з позначкою, для файлів, які читає 1С. Порожньо, якщо час не розібрати."""
    try:
        d = datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return ""
    return (d.replace(tzinfo=TZ) if d.tzinfo is None else d).astimezone(timezone.utc).isoformat(timespec="seconds")
