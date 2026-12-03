"""Спільне для всіх тестів."""
import os
import time

os.environ["TZ"] = os.environ.get("REYS_TEST_TZ", "Europe/Kyiv")    # пояс «сервера» для тестів; REYS_TEST_TZ=UTC — як на справжньому
time.tzset()

import sys

import pytest


@pytest.fixture(autouse=True)
def no_real_bot_schedule():
    """На сервері поруч лежить справжній reys_hours (графік бота, 6–21) — тести його читати не мають.
    Поки тест сам не підставить свій, модуля «немає», і години беруться за замовчуванням 9–18."""
    keep = sys.modules.get("reys_hours", ...)
    sys.modules["reys_hours"] = None            # import reys_hours → ImportError
    yield
    if keep is ...:
        sys.modules.pop("reys_hours", None)
    else:
        sys.modules["reys_hours"] = keep
