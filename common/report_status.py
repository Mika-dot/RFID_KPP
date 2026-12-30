"""Safe, shared diagnostics for the Web and the host report worker."""
from __future__ import annotations

from contextlib import contextmanager
import logging
import re

log = logging.getLogger("perimeter.efficiency-report")

STAGES = {
    "warehouse": "Адресный склад (Warehouse)",
    "registry": "Распорядки 1С (RfidTags)",
    "events": "События КПП (KPP_ReelEvents)",
    "raw_summary": "Сводка чтений RFID (RFID_Tags)",
    "raw": "Чтения RFID (RFID_Tags)",
    "calculation": "Расчёт показателей",
    "excel": "Формирование Excel",
    "preview": "Предпросмотр и письмо",
    "source": "Чтение через узлы",
    "reserve": "Резервная копия",
}
REASONS = {
    "lock": "истекло время ожидания блокировки SQL",
    "deadlock": "SQL прервал запрос из-за взаимной блокировки",
    "timeout": "истекло время ожидания ответа",
    "connection": "нет соединения с источником",
    "schema": "не удалось прочитать таблицу или столбец",
    "access": "источник отклонил доступ",
    "limit": "превышен лимит объёма, выберите меньший период",
    "validation": "данные не прошли проверку",
    "offline": "серверы не ответили",
    "storage": "ошибка записи на диск",
    "configuration": "подключение не настроено",
    "busy": "источник занят",
    "failed": "операция не выполнена",
}


class ReportConfigurationError(ValueError):
    """The selected data source is not configured."""


class ReportLimit(ValueError):
    """A controlled row cap, not an ODBC error."""


def sql_reason(exc):
    # Never log the driver message, a connection string or any SQL parameters.
    if isinstance(exc, ReportConfigurationError):
        return "configuration"
    if isinstance(exc, ReportLimit):
        return "limit"
    state = str(exc.args[0]) if exc.args else ""
    if state in {"42000", "HYT00", "HY000"} and any("(1222)" in str(arg) for arg in exc.args[1:]):
        return "lock"
    if state == "40001" and any("(1205)" in str(arg) for arg in exc.args[1:]):
        return "deadlock"
    if state in {"HYT00", "HYT01", "S1T00"} or isinstance(exc, TimeoutError):
        return "timeout"
    if re.fullmatch(r"08[A-Z0-9]{3}", state):
        return "connection"
    if state in {"42S02", "42S22"}:
        return "schema"
    if state == "28000":
        return "access"
    return "validation" if isinstance(exc, ValueError) else "failed"


class ReportFailure(RuntimeError):
    def __init__(self, stage, reason="failed"):
        self.stage = stage if isinstance(stage, str) and stage in STAGES else "source"
        self.reason = reason if isinstance(reason, str) and reason in REASONS else "failed"
        super().__init__(f"{STAGES[self.stage]} — {REASONS[self.reason]}.")


@contextmanager
def checking(stage):
    try:
        yield
    except ReportFailure:
        raise
    except Exception as exc:
        error = ReportFailure(stage, sql_reason(exc))
        log.warning("report_stage_failed stage=%s reason=%s error_class=%s",
                    stage, error.reason, type(exc).__name__)
        raise error from exc
