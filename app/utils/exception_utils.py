# -*- coding: utf-8 -*-
import traceback
import sys


class ExceptionUtils:
    @classmethod
    def exception_traceback(cls, e):
        # 已在业务边界分类的异常不再创建系统告警。
        caller = sys._getframe(1)
        module = caller.f_globals.get("__name__", "")
        if (isinstance(e, Exception) and not isinstance(e, (ValueError, InterruptedError, LookupError))
                and type(e).__name__ not in ("RecognitionCancelled", "BudgetExceeded", "ExpatError")
                and not module.startswith(("app.downloader", "app.indexer", "app.mediaserver", "app.message"))):
            from app.alerts import internal
            internal(module, caller.f_lineno, e)
        print(f"\nException: {str(e)}\nCallstack:\n{traceback.format_exc()}\n")
