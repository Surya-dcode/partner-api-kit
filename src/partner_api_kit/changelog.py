"""Public API changelog. The handoff doc prints this; add an entry with every release.

Internal changes that do not reach the API (such as the renamed technician column in
``db.py``) are not listed, because partners cannot see them.
"""

CHANGELOG: list[tuple[str, list[str]]] = [
    (
        "1.1.0",
        [
            "Added `GET /v1/sites/{site_id}` and the `read:sites` scope.",
            "Additive only: no field, parameter or status code was removed or changed.",
        ],
    ),
    (
        "1.0.0",
        [
            "First release: work order list, fetch and status updates; "
            "`work_order.updated` webhooks.",
        ],
    ),
]
