# SPDX-License-Identifier: Apache-2.0

from pyramid.httpexceptions import HTTPBadRequest, HTTPNotFound, HTTPSeeOther
from pyramid.view import view_config
from sqlalchemy import select

from warehouse.admin.flags import AdminFlagValue
from warehouse.authnz import Permissions
from warehouse.manage.views.view_helpers import parse_uuid
from warehouse.packaging.removals import MAX_ATTEMPTS, FileRemoval, direct_owner
from warehouse.utils import now


@view_config(
    route_name="admin.file_removals",
    permission=Permissions.AdminProjectsDelete,
    renderer="admin/file_removals.html",
    request_method="GET",
    uses_session=True,
    require_reauth=True,
)
def file_removals(request):
    if "file_removal.factory" not in request.registry:
        raise HTTPNotFound
    try:
        page = int(request.GET.get("page", "1"))
    except ValueError:
        raise HTTPBadRequest
    if not 1 <= page <= 10000:
        raise HTTPBadRequest
    rows = request.db.scalars(
        select(FileRemoval)
        .order_by(
            (FileRemoval.state == "pending").desc(),
            FileRemoval.created.desc(),
            FileRemoval.id,
        )
        .offset((page - 1) * 25)
        .limit(26)
    ).all()
    return {
        "removals": rows[:25],
        "page": page,
        "more": len(rows) > 25,
        "max_attempts": MAX_ATTEMPTS,
        "current_time": now(),
    }


@view_config(
    route_name="admin.file_removals",
    permission=Permissions.AdminProjectsDelete,
    request_method="POST",
    uses_session=True,
    require_reauth=True,
    require_csrf=True,
    require_methods=False,
)
def review_removal(request):
    if "file_removal.factory" not in request.registry:
        raise HTTPNotFound
    row = request.db.scalar(
        select(FileRemoval)
        .filter_by(id=parse_uuid(request.POST.get("request_id")))
        .with_for_update()
    )
    if row is None:
        raise HTTPNotFound
    decision = request.POST.get("decision")
    if (
        decision not in {"approve", "decline"}
        or row.state != "pending"
        or request.user.id == row.requester_id
        or request.POST.get("filename") != row.filename
    ):
        raise HTTPBadRequest("Check the decision, reviewer and exact filename.")
    if decision == "approve" and (
        request.POST.get("verified") != "yes"
        or request.flags.enabled(AdminFlagValue.DISALLOW_DELETION)
        or (
            row.publisher_id
            and not direct_owner(request.db, row.project_id, row.requester_id)
        )
    ):
        raise HTTPBadRequest("Approval requires verification and enabled deletions.")

    row.decide(request.user, approve=decision == "approve")
    request.session.flash("Review recorded.", queue="success")
    return HTTPSeeOther(request.route_path("admin.file_removals"))
