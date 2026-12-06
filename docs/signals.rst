=======
Signals
=======

There are six signals that defined now, they will be send by models.

The four row-level signals (``pre_save``, ``post_save``, ``pre_delete`` and
``post_delete``) are dispatched for single-row :meth:`Model.save()` and
:meth:`Model.delete()` calls. They are suppressed inside a
:func:`tortoise.batch.bulk_save` transaction, which instead dispatches the
batch-level ``pre_bulk_save`` and ``post_bulk_save`` signals exactly once per
operation — the completion signal only fires after the transaction committed.
See :doc:`batch` for details.

.. automodule:: tortoise.signals
    :members:
    :undoc-members:
    :show-inheritance:
