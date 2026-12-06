.. _contrib_pydantic:

======================
Pydantic serialisation
======================

Tortoise ORM has a Pydantic plugin that will generate Pydantic Models from Tortoise Models, and then provides helper functions to serialise that model and its related objects.

We currently only support generating Pydantic objects for serialisation, and no deserialisation at this stage.

See the :ref:`examples_pydantic`

.. rst-class:: emphasize-children

Tutorial
========

.. rst-class:: html-toggle

1: Basic usage
--------------

Here we introduce:

* Creating a Pydantic model from a Tortoise model
* Docstrings & doc-comments are used
* Evaluating the generated schema
* Simple serialisation with both ``.model_dump()`` and ``.model_dump_json()``

Source to example: :ref:`example_pydantic_tut1`

Lets start with a basic Tortoise Model:

.. code-block:: py3

    from tortoise import fields
    from tortoise.models import Model

    class Tournament(Model):
        """
        This references a Tournament
        """
        id = fields.IntField(primary_key=True)
        name = fields.CharField(max_length=100)
        #: The date-time the Tournament record was created at
        created_at = fields.DatetimeField(auto_now_add=True)

| To create a Pydantic model from that one would call:
| :meth:`tortoise.contrib.pydantic.creator.pydantic_model_creator`

.. code-block:: py3

    from tortoise.contrib.pydantic import pydantic_model_creator

    Tournament_Pydantic = pydantic_model_creator(Tournament)

And now have a `Pydantic Model <https://docs.pydantic.dev/latest/concepts/models/>`__ that can be used for representing schema and serialisation.

The JSON-Schema of ``Tournament_Pydantic`` is now:

.. code-block:: py3

    >>> print(Tournament_Pydantic.schema())
    {
        'title': 'Tournament',
        'description': 'This references a Tournament',
        'type': 'object',
        'properties': {
            'id': {
                'title': 'Id',
                'type': 'integer'
            },
            'name': {
                'title': 'Name',
                'type': 'string'
            },
            'created_at': {
                'title': 'Created At',
                'description': 'The date-time the Tournament record was created at',
                'type': 'string',
                'format': 'date-time'
            }
        }
    }

Note how the class docstring and doc-comment ``#:`` is included as descriptions in the Schema.

To serialise an object it is simply *(in an async context)*:

.. code-block:: py3

    tournament = await Tournament.create(name="New Tournament")
    tourpy = await Tournament_Pydantic.from_tortoise_orm(tournament)

And one could get the contents by using `regular Pydantic-object methods <https://docs.pydantic.dev/latest/concepts/serialization/>`_, such as ``.model_dump()`` or ``.model_dump_json()``

.. code-block:: py3

    >>> print(tourpy.model_dump())
    {
        'id': 1,
        'name': 'New Tournament',
        'created_at': datetime.datetime(2020, 3, 1, 20, 28, 9, 346808)
    }
    >>> print(tourpy.model_dump_json())
    {
        "id": 1,
        "name": "New Tournament",
        "created_at": "2020-03-01T20:28:09.346808"
    }


.. rst-class:: html-toggle

2: Querysets & Lists
--------------------

Here we introduce:

* Creating a list-model to serialise a queryset
* Default sorting is honoured

Source to example: :ref:`example_pydantic_tut2`

.. code-block:: py3

    from tortoise import fields
    from tortoise.models import Model

    class Tournament(Model):
        """
        This references a Tournament
        """
        id = fields.IntField(primary_key=True)
        name = fields.CharField(max_length=100)
        #: The date-time the Tournament record was created at
        created_at = fields.DatetimeField(auto_now_add=True)

        class Meta:
            # Define the default ordering
            #  the pydantic serialiser will use this to order the results
            ordering = ["name"]

| To create a Pydantic list-model from that one would call:
| :meth:`tortoise.contrib.pydantic.creator.pydantic_queryset_creator`

.. code-block:: py3

    from tortoise.contrib.pydantic import pydantic_queryset_creator

    Tournament_Pydantic_List = pydantic_queryset_creator(Tournament)

And now have a `Pydantic Model <https://docs.pydantic.dev/latest/concepts/models/>`__ that can be used for representing schema and serialisation.

The JSON-Schema of ``Tournament_Pydantic_List`` is now:

.. code-block:: py3

    >>> print(Tournament_Pydantic_List.schema())
    {
        'title': 'Tournaments',
        'description': 'This references a Tournament',
        'type': 'array',
        'items': {
            '$ref': '#/definitions/Tournament'
        },
        'definitions': {
            'Tournament': {
                'title': 'Tournament',
                'description': 'This references a Tournament',
                'type': 'object',
                'properties': {
                    'id': {
                        'title': 'Id',
                        'type': 'integer'
                    },
                    'name': {
                        'title': 'Name',
                        'type': 'string'
                    },
                    'created_at': {
                        'title': 'Created At',
                        'description': 'The date-time the Tournament record was created at',
                        'type': 'string',
                        'format': 'date-time'
                    }
                }
            }
        }
    }

Note that the ``Tournament`` is now not the root. A simple list is.

To serialise an object it is simply *(in an async context)*:

.. code-block:: py3

    # Create objects
    await Tournament.create(name="New Tournament")
    await Tournament.create(name="Another")
    await Tournament.create(name="Last Tournament")

    tourpy = await Tournament_Pydantic_List.from_queryset(Tournament.all())

And one could get the contents by using `regular Pydantic-object methods <https://docs.pydantic.dev/latest/concepts/serialization/>`_, such as ``.model_dump()`` or ``.model_dump_json()``

.. code-block:: py3

    >>> print(tourpy.model_dump())
    {
        'root': [
            {
                'id': 2,
                'name': 'Another',
                'created_at': datetime.datetime(2020, 3, 2, 6, 53, 39, 776504)
            },
            {
                'id': 3,
                'name': 'Last Tournament',
                'created_at': datetime.datetime(2020, 3, 2, 6, 53, 39, 776848)
            },
            {
                'id': 1,
                'name': 'New Tournament',
                'created_at': datetime.datetime(2020, 3, 2, 6, 53, 39, 776211)
            }
        ]
    }
    >>> print(tourpy.model_dump_json())
    [
        {
            "id": 2,
            "name": "Another",
            "created_at": "2020-03-02T06:53:39.776504"
        },
        {
            "id": 3,
            "name": "Last Tournament",
            "created_at": "2020-03-02T06:53:39.776848"
        },
        {
            "id": 1,
            "name": "New Tournament",
            "created_at": "2020-03-02T06:53:39.776211"
        }
    ]

Note how ``.model_dump()`` has a ``root`` element with the list, but the ``.model_dump_json()`` has the list as root.
Also note how the results are sorted alphabetically by ``name``.


.. rst-class:: html-toggle

3: Relations & Early-init
-------------------------
Here we introduce:

* Relationships
* Early model init

.. note::

    The part of this tutorial about early-init is only required if you need to generate the pydantic models **before** you have initialised Tortoise ORM.

    Look at :ref:`example_pydantic_basic` (in function ``run``) to see where the ``*_creator is only`` called **after** we initialised Tortoise ORM properly, in that case an early init is not needed.

Source to example: :ref:`example_pydantic_tut3`

We define our models with a relationship:

.. code-block:: py3

    from tortoise import fields
    from tortoise.models import Model

    class Tournament(Model):
        """
        This references a Tournament
        """

        id = fields.IntField(primary_key=True)
        name = fields.CharField(max_length=100)
        #: The date-time the Tournament record was created at
        created_at = fields.DatetimeField(auto_now_add=True)

    class Event(Model):
        """
        This references an Event in a Tournament
        """

        id = fields.IntField(primary_key=True)
        name = fields.CharField(max_length=100)
        created_at = fields.DatetimeField(auto_now_add=True)

        tournament = fields.ForeignKeyField(
            "models.Tournament", related_name="events", description="The Tournament this happens in"
        )

Next we create our `Pydantic Model <https://docs.pydantic.dev/latest/concepts/models/>`__ using ``pydantic_model_creator``:

.. code-block:: py3

    from tortoise.contrib.pydantic import pydantic_model_creator

    Tournament_Pydantic = pydantic_model_creator(Tournament)

The JSON-Schema of ``Tournament_Pydantic`` is now:

.. code-block:: py3

    >>> print(Tournament_Pydantic.schema())
    {
        'title': 'Tournament',
        'description': 'This references a Tournament',
        'type': 'object',
        'properties': {
            'id': {
                'title': 'Id',
                'type': 'integer'
            },
            'name': {
                'title': 'Name',
                'type': 'string'
            },
            'created_at': {
                'title': 'Created At',
                'description': 'The date-time the Tournament record was created at',
                'type': 'string',
                'format': 'date-time'
            }
        }
    }

Oh no! Where is the relation?

Because the models have not fully initialised, it doesn't know about the relations at this stage.

We need to initialise our model relationships early using :meth:`tortoise.Tortoise.init_models`

.. code-block:: py3

    from tortoise import Tortoise

    Tortoise.init_models(["__main__"], "models")
    # Now lets try again
    Tournament_Pydantic = pydantic_model_creator(Tournament)

The JSON-Schema of ``Tournament_Pydantic`` is now:

.. code-block:: py3

    >>> print(Tournament_Pydantic.schema())
    {
        'title': 'Tournament',
        'description': 'This references a Tournament',
        'type': 'object',
        'properties': {
            'id': {
                'title': 'Id',
                'type': 'integer'
            },
            'name': {
                'title': 'Name',
                'type': 'string'
            },
            'created_at': {
                'title': 'Created At',
                'description': 'The date-time the Tournament record was created at',
                'type': 'string',
                'format': 'date-time'
            },
            'events': {
                'title': 'Events',
                'description': 'The Tournament this happens in',
                'type': 'array',
                'items': {
                    '$ref': '#/definitions/Event'
                }
            }
        },
        'definitions': {
            'Event': {
                'title': 'Event',
                'description': 'This references an Event in a Tournament',
                'type': 'object',
                'properties': {
                    'id': {
                        'title': 'Id',
                        'type': 'integer'
                    },
                    'name': {
                        'title': 'Name',
                        'type': 'string'
                    },
                    'created_at': {
                        'title': 'Created At',
                        'type': 'string',
                        'format': 'date-time'
                    }
                }
            }
        }
    }

Aha! that's much better.

Note we can also create a model for ``Event`` the same way, and it should just work:

.. code-block:: py3

    Event_Pydantic = pydantic_model_creator(Event)

    >>> print(Event_Pydantic.schema())
    {
        'title': 'Event',
        'description': 'This references an Event in a Tournament',
        'type': 'object',
        'properties': {
            'id': {
                'title': 'Id',
                'type': 'integer'
            },
            'name': {
                'title': 'Name',
                'type': 'string'
            },
            'created_at': {
                'title': 'Created At',
                'type': 'string',
                'format': 'date-time'
            },
            'tournament': {
                'title': 'Tournament',
                'description': 'The Tournament this happens in',
                'allOf': [
                    {
                        '$ref': '#/definitions/Tournament'
                    }
                ]
            }
        },
        'definitions': {
            'Tournament': {
                'title': 'Tournament',
                'description': 'This references a Tournament',
                'type': 'object',
                'properties': {
                    'id': {
                        'title': 'Id',
                        'type': 'integer'
                    },
                    'name': {
                        'title': 'Name',
                        'type': 'string'
                    },
                    'created_at': {
                        'title': 'Created At',
                        'description': 'The date-time the Tournament record was created at',
                        'type': 'string',
                        'format': 'date-time'
                    }
                }
            }
        }
    }

And that also has the relation defined!

Note how both schema's don't follow relations back. This is on by default, and in a later tutorial we will show the options.

Lets create and serialise the objects and see what they look like *(in an async context)*:

.. code-block:: py3

    # Create objects
    tournament = await Tournament.create(name="New Tournament")
    event = await Event.create(name="The Event", tournament=tournament)

    # Serialise Tournament
    tourpy = await Tournament_Pydantic.from_tortoise_orm(tournament)

    >>> print(tourpy.model_dump_json())
    {
        "id": 1,
        "name": "New Tournament",
        "created_at": "2020-03-02T07:23:27.731656",
        "events": [
            {
                "id": 1,
                "name": "The Event",
                "created_at": "2020-03-02T07:23:27.732492"
            }
        ]
    }

And serialising the event *(in an async context)*:

.. code-block:: py3

    eventpy = await Event_Pydantic.from_tortoise_orm(event)

    >>> print(eventpy.model_dump_json())
    {
        "id": 1,
        "name": "The Event",
        "created_at": "2020-03-02T07:23:27.732492",
        "tournament": {
            "id": 1,
            "name": "New Tournament",
            "created_at": "2020-03-02T07:23:27.731656"
        }
    }


.. rst-class:: html-toggle

4: PydanticMeta & Callables
---------------------------

Here we introduce:

* Configuring model creator via ``PydanticMeta`` class.
* Using callable functions to annotate extra data.

Source to example: :ref:`example_pydantic_tut4`

Let's add some methods that calculate data, and tell the creators to use them:

.. code-block:: py3

    class Tournament(Model):
        """
        This references a Tournament
        """

        id = fields.IntField(primary_key=True)
        name = fields.CharField(max_length=100)
        created_at = fields.DatetimeField(auto_now_add=True)

        # It is useful to define the reverse relations manually so that type checking
        #  and auto completion work
        events: fields.ReverseRelation["Event"]

        def name_length(self) -> int:
            """
            Computed length of name
            """
            return len(self.name)

        def events_num(self) -> int:
            """
            Computed team size
            """
            try:
                return len(self.events)
            except NoValuesFetched:
                return -1

        class PydanticMeta:
            # Let's exclude the created timestamp
            exclude = ("created_at",)
            # Let's include two callables as computed columns
            computed = ("name_length", "events_num")


    class Event(Model):
        """
        This references an Event in a Tournament
        """

        id = fields.IntField(primary_key=True)
        name = fields.CharField(max_length=100)
        created_at = fields.DatetimeField(auto_now_add=True)

        tournament = fields.ForeignKeyField(
            "models.Tournament", related_name="events", description="The Tournament this happens in"
        )

        class Meta:
            ordering = ["name"]

        class PydanticMeta:
            exclude = ("created_at",)

There is much to unpack here.

Firstly, we defined a ``PydanticMeta`` block, and in there is configuration options for the pydantic model creator.
See :class:`tortoise.contrib.pydantic.descriptions.PydanticMetaData` for the available options.

Secondly, we excluded ``created_at`` in both models, as we decided it provided no benefit.

Thirly, we added two callables: ``name_length`` and ``events_num``. We want these as part of the result set.
Note that callables/computed fields require manual specification of return type, as without this we can't determine the record type which is needed to create a valid Pydantic schema.
This is not needed for standard Tortoise ORM fields, as the fields already define a valid type.

Note that the Pydantic serializer can't call async methods, but since the tortoise helpers pre-fetch relational data, it is available before serialization.
So we don't need to await the relation.
We should however protect against the case where no prefetching was done, hence catching and handling the ``tortoise.exceptions.NoValuesFetched`` exception.

Next we create our `Pydantic Model <https://docs.pydantic.dev/latest/concepts/models/>`__ using ``pydantic_model_creator``:

.. code-block:: py3

    from tortoise import Tortoise

    Tortoise.init_models(["__main__"], "models")
    Tournament_Pydantic = pydantic_model_creator(Tournament)

The JSON-Schema of ``Tournament_Pydantic`` is now:

.. code-block:: json

    {
        "title": "Tournament",
        "description": "This references a Tournament",
        "type": "object",
        "properties": {
            "id": {
                "title": "Id",
                "type": "integer"
            },
            "name": {
                "title": "Name",
                "type": "string"
            },
            "events": {
                "title": "Events",
                "description": "The Tournament this happens in",
                "type": "array",
                "items": {
                    "$ref": "#/definitions/Event"
                }
            },
            "name_length": {
                "title": "Name Length",
                "description": "Computes length of name",
                "type": "integer"
            },
            "events_num": {
                "title": "Events Num",
                "description": "Computes team size.",
                "type": "integer"
            }
        },
        "definitions": {
            "Event": {
                "title": "Event",
                "description": "This references an Event in a Tournament",
                "type": "object",
                "properties": {
                    "id": {
                        "title": "Id",
                        "type": "integer"
                    },
                    "name": {
                        "title": "Name",
                        "type": "string"
                    }
                }
            }
        }
    }

Note that ``created_at`` is removed, and ``name_length`` & ``events_num`` is added.

Lets create and serialise the objects and see what they look like *(in an async context)*:

.. code-block:: py3

    # Create objects
    tournament = await Tournament.create(name="New Tournament")
    await Event.create(name="Event 1", tournament=tournament)
    await Event.create(name="Event 2", tournament=tournament)

    # Serialise Tournament
    tourpy = await Tournament_Pydantic.from_tortoise_orm(tournament)

    >>> print(tourpy.model_dump_json())
    {
        "id": 1,
        "name": "New Tournament",
        "events": [
            {
                "id": 1,
                "name": "Event 1"
            },
            {
                "id": 2,
                "name": "Event 2"
            }
        ],
        "name_length": 14,
        "events_num": 2
    }



Creators
========

.. automodule:: tortoise.contrib.pydantic.creator
    :members:
    :exclude-members: PydanticMeta

PydanticMeta
============

.. autoclass:: tortoise.contrib.pydantic.descriptions.PydanticMetaData
    :members:

Model classes
=============

.. automodule:: tortoise.contrib.pydantic.base
    :members:

Versioned contracts
===================

``pydantic_model_creator`` produces the ORM-facing serialisation shape.  For
external API contracts that evolve over time Tortoise additionally ships a
versioned contract layer in
:mod:`tortoise.contrib.pydantic.contract`.  A :class:`~tortoise.contrib.pydantic.contract.FieldSpec`
is the single field description used by all three stages:

* generation -- :meth:`ContractSpec.create_pydantic_model
  <tortoise.contrib.pydantic.contract.ContractSpec.create_pydantic_model>`
  builds the Pydantic model from the specs;
* validation -- :meth:`ContractSpec.validate
  <tortoise.contrib.pydantic.contract.ContractSpec.validate>` validates
  payloads and returns path-aware errors;
* serialisation -- :meth:`ContractSpec.dump
  <tortoise.contrib.pydantic.contract.ContractSpec.dump>` /
  :meth:`~tortoise.contrib.pydantic.contract.ContractSpec.dump_json` use the
  same specs and aliases.

Relation fields accept a related primary key, a nested object or ``null`` (when
nullable), so the ORM and the wire contract never disagree about the type.
Absent keys and explicit ``null`` are reported separately through
:class:`~tortoise.contrib.pydantic.contract.Presence`:

.. code-block:: py3

    from tortoise.contrib.pydantic import ContractSpec, Presence

    contract = ContractSpec.build(Event, version="1", include=("event_id", "name", "tournament"))
    result = contract.validate({"event_id": 1, "name": "Demo"})
    assert result.ok
    assert result.presence["tournament"] is Presence.MISSING

    result = contract.validate({"event_id": 1, "name": "Demo", "tournament": None})
    assert result.presence["tournament"] is Presence.NULL

Validation failures are converted to
:class:`~tortoise.contrib.pydantic.contract.ContractValidationError` whose
errors carry the model field path (including nested relations), for example
``EventContract_v1.tournament.name``.

Contract versions and legacy aliases
------------------------------------

Each :class:`~tortoise.contrib.pydantic.contract.ContractSpec` has a version
and per-field current aliases plus ``legacy_aliases`` that older clients still
send.  All versions are registered in a
:class:`~tortoise.contrib.pydantic.contract.ContractRegistry` and stay alive
during a migration window:

.. code-block:: py3

    from tortoise.contrib.pydantic import ContractManager, ContractVersionSpec

    manager = ContractManager()
    manager.build_versions(
        Event,
        [
            ContractVersionSpec(version="1", field_aliases={"name": "eventName"}),
            ContractVersionSpec(
                version="2",
                field_aliases={"name": "title"},
                legacy_aliases={"name": ("eventName",)},
                supersedes="1",
            ),
        ],
    )
    manager.set_initial(Event, "1")

    # Old client pinned to v1 keeps using the old alias.
    manager.validate(Event, {"event_id": 1, "eventName": "Old"}, version="1")
    # New client uses v2; the v1 alias is still accepted on v2.
    manager.validate(Event, {"event_id": 1, "title": "New"}, version="2")
    manager.validate(Event, {"event_id": 1, "eventName": "Legacy"}, version="2")

A client asking for an unknown version gets an explicit, observable
degradation (:class:`~tortoise.contrib.pydantic.contract.ResolvedContract` with
``degraded=True`` and a reason) instead of a silent shape mismatch; the
``RAISE`` policy turns it into
:class:`~tortoise.contrib.pydantic.contract.UnknownContractVersionError`.

Payload migration and safe degradation
--------------------------------------

:class:`~tortoise.contrib.pydantic.contract.ContractMigrator` builds a graph of
version-to-version transforms (including automatic alias-rename migrations
between two specs).  Transforms that raise
:class:`~tortoise.contrib.pydantic.contract.ContractMigrationUnsafe` or fail a
``safe_check`` are not forced through: :meth:`migrate_safe
<tortoise.contrib.pydantic.contract.ContractMigrator.migrate_safe>` returns a
degraded :class:`~tortoise.contrib.pydantic.contract.MigrationOutcome` with the
original payload, and
:meth:`migrate_many
<tortoise.contrib.pydantic.contract.ContractMigrator.migrate_many>` aggregates
a batch report.

Validate-first rollout and runtime rollback
-------------------------------------------

:class:`~tortoise.contrib.pydantic.contract.RolloutManager` gates the default
path behind ``stage`` -> ``validate_staging`` (samples plus migration and
custom checks) -> ``commit``; :meth:`promote
<tortoise.contrib.pydantic.contract.RolloutManager.promote>` runs the whole
sequence and never switches the default when validation fails.
:meth:`rollback <tortoise.contrib.pydantic.contract.RolloutManager.rollback>`
restores the previous default in-process -- no restart required -- and every
registered version remains usable, so old clients keep working after a
rollback.

The module is fully additive: ``pydantic_model_creator`` and the JSON output it
produces are unchanged.

.. automodule:: tortoise.contrib.pydantic.contract
    :members:
