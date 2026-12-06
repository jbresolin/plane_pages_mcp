"""Which modules a work item belongs to.

Plane CE's REST API (checked in the v1.3.1 source) does not include a work
item's modules in the work item itself. The only REST route is the other way
round: list the work items of one module, one request per module, which
would spend the API's 60-requests-a-minute allowance on a single lookup.

So the modules are read from Plane's database, in one query, and only when
the server's database role has been granted SELECT on ``modules`` and
``module_issues`` (README, "Database role"). Nothing is written.

The important part is what happens when they cannot be read. Then the answer
is ``None``, meaning "unknown", and the tools leave the ``modules`` key out
of their result. An empty list is never used for "unknown": a client that
decides permissions from a work item's modules must be able to tell "this
item is in no module" from "this server cannot say".
"""

from __future__ import annotations

import logging

from .db import WORK_ITEM_MODULES_GRANT, Database

log = logging.getLogger("plane_pages_mcp.work_item_modules")


def modules_by_work_item(
    db: Database | None, work_item_ids: list[str]
) -> dict[str, list[dict[str, str]]] | None:
    """Modules of each work item, or None when they cannot be read.

    On success every requested id is a key; a work item in no module maps to
    an empty list. None is returned when there is no database, when the role
    lacks the grant, or when the lookup fails for any reason.
    """
    if db is None:
        return None
    try:
        if not db.can_read_work_item_modules():
            log.debug("work-item modules not readable: missing %s", WORK_ITEM_MODULES_GRANT)
            return None
        found = db.modules_of_issues(work_item_ids)
    except Exception as exc:  # unknown is the safe answer to any failure
        log.warning("could not read work-item modules: %s: %s", type(exc).__name__, exc)
        return None
    return {work_item_id: found.get(work_item_id, []) for work_item_id in work_item_ids}
