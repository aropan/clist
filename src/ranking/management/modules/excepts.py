#!/usr/bin/env python


from utils.requester import FailOnGetResponse, ProxyLimitReached  # ruff: ignore[unused-import]


class BaseException(Exception):
    def __init__(self, *args):
        super().__init__(*args)

    def __str__(self):
        return f"{self.__class__.__name__}: {super().__str__()}"


class InitModuleException(BaseException):
    pass


class ExceptionParseStandings(BaseException):
    def __init__(self, *args, preserve_reparse=False):
        super().__init__(*args)
        self.preserve_reparse = preserve_reparse


class ExceptionParseAccounts(BaseException):
    pass
