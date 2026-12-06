from __future__ import annotations

from collections.abc import Callable
from enum import Enum
from typing import TypeVar

T = TypeVar("T")
FuncType = Callable[[T], T]
Signals = Enum(
    "Signals",
    [
        "pre_save",
        "post_save",
        "pre_delete",
        "post_delete",
        # Batch-level signals, dispatched once per bulk operation instead of per row.
        "pre_bulk_save",
        "post_bulk_save",
    ],
)


def post_save(*senders) -> FuncType:
    """
    Register given models post_save signal.

    :param senders: Model class
    """

    def decorator(f: T) -> T:
        for sender in senders:
            sender.register_listener(Signals.post_save, f)
        return f

    return decorator


def pre_save(*senders) -> FuncType:
    """
    Register given models pre_save signal.

    :param senders: Model class
    """

    def decorator(f: T) -> T:
        for sender in senders:
            sender.register_listener(Signals.pre_save, f)
        return f

    return decorator


def pre_delete(*senders) -> FuncType:
    """
    Register given models pre_delete signal.

    :param senders: Model class
    """

    def decorator(f: T) -> T:
        for sender in senders:
            sender.register_listener(Signals.pre_delete, f)
        return f

    return decorator


def post_delete(*senders) -> FuncType:
    """
    Register given models post_delete signal.

    :param senders: Model class
    """

    def decorator(f: T) -> T:
        for sender in senders:
            sender.register_listener(Signals.post_delete, f)
        return f

    return decorator


def pre_bulk_save(*senders) -> FuncType:
    """
    Register given models pre_bulk_save signal.

    The listener is called once, before the transaction of a
    :func:`tortoise.batch.bulk_save` operation is committed, with the
    :class:`~tortoise.batch.BatchOperation` about to be executed.

    :param senders: Model class
    """

    def decorator(f: T) -> T:
        for sender in senders:
            sender.register_listener(Signals.pre_bulk_save, f)
        return f

    return decorator


def post_bulk_save(*senders) -> FuncType:
    """
    Register given models post_bulk_save signal.

    The listener is called once, after a successful
    :func:`tortoise.batch.bulk_save` commit, with the finalized
    :class:`~tortoise.batch.BatchResult`. It is never called for a rolled-back
    or cancelled operation.

    :param senders: Model class
    """

    def decorator(f: T) -> T:
        for sender in senders:
            sender.register_listener(Signals.post_bulk_save, f)
        return f

    return decorator
