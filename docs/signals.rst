=======
Signals
=======

There are four signals that defined now, they will be send by models.

Post-write signals (``post_save`` and ``post_delete``) are only published
after the enclosing database transaction has committed. When a write happens
inside :func:`~tortoise.transactions.in_transaction`, the signal is held back
until the outermost transaction commits; if that transaction (or a nested
savepoint) is rolled back, the signal is discarded and never delivered. This
guarantees listeners never observe rows that were subsequently rolled back.
Outside of a transaction the signals continue to fire immediately, as before.

.. automodule:: tortoise.signals
    :members:
    :undoc-members:
    :show-inheritance:
