# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import collections
import logging
import re
import typing

from datetime import UTC, datetime, timedelta
from pathlib import Path

import opensearchpy

from pyramid.events import NewResponse, subscriber
from pyramid.exceptions import PredicateMismatch
from pyramid.httpexceptions import (
    HTTPBadRequest,
    HTTPError,
    HTTPException,
    HTTPForbidden,
    HTTPInternalServerError,
    HTTPMovedPermanently,
    HTTPNotFound,
    HTTPRequestEntityTooLarge,
    HTTPSeeOther,
    HTTPServiceUnavailable,
    HTTPTooManyRequests,
    exception_response,
    status_map,
)
from pyramid.i18n import make_localizer
from pyramid.interfaces import ITranslationDirectories
from pyramid.renderers import render_to_response
from pyramid.response import FileResponse, Response
from pyramid.view import (
    exception_view_config,
    forbidden_view_config,
    notfound_view_config,
    view_config,
    view_defaults,
)
from pyramid_openapi3.exceptions import RequestValidationError, ResponseValidationError
from sqlalchemy import func, text
from sqlalchemy.sql import exists, expression
from trove_classifiers import deprecated_classifiers, sorted_classifiers
from webob.multidict import MultiDict

from warehouse.accounts import REDIRECT_FIELD_NAME
from warehouse.accounts.models import User
from warehouse.api.problems import PROBLEM_CONTENT_TYPE, problem, problem_details
from warehouse.cache.http import add_vary, cache_control
from warehouse.cache.origin import origin_cache
from warehouse.classifiers.models import Classifier
from warehouse.db import DatabaseNotAvailableError
from warehouse.errors import WarehouseDenied
from warehouse.forms import SetLocaleForm
from warehouse.i18n import LOCALE_ATTR
from warehouse.metrics import IMetricsService
from warehouse.packaging.models import (
    File,
    Project,
    ProjectFactory,
    Release,
    ReleaseClassifiers,
)
from warehouse.rate_limiting import IRateLimiter
from warehouse.rate_limiting.headers import record_rate_limit
from warehouse.search.queries import SEARCH_FILTER_ORDER, get_opensearch_query
from warehouse.utils.cors import _CORS_HEADERS
from warehouse.utils.http import is_safe_url
from warehouse.utils.paginate import OpenSearchPage, paginate_url_factory
from warehouse.utils.row_counter import RowCount

if typing.TYPE_CHECKING:
    from pyramid.request import Request

logger = logging.getLogger(__name__)

JSON_REGEX = r"^/pypi/([^\/]+)\/?([^\/]+)?/json\/?$"
json_path = re.compile(JSON_REGEX)
SIMPLE_PATH = re.compile(r"^/simple(?:/|\Z)")


def _is_simple_error(request: Request, response: Response) -> bool:
    # The sanity tween can return a 400 because request.path_info failed to decode.
    path = request.environ.get("PATH_INFO", "")
    return isinstance(response, HTTPError) and SIMPLE_PATH.match(path) is not None


@subscriber(NewResponse)
def simple_error(event: NewResponse) -> None:
    """Format Simple API errors as PEP 847 problem details."""
    exc = event.response
    if not _is_simple_error(event.request, exc):
        return

    if exc.content_type != PROBLEM_CONTENT_TYPE:
        exc.json = problem_details(type(exc), exc.detail or exc.explanation)
        exc.content_type = PROBLEM_CONTENT_TYPE

    # The origin cache callback can set a TTL even when the view failed.
    exc.headers.pop("Surrogate-Control", None)
    exc.headers["Cache-Control"] = "no-store"
    exc.headers.update(_CORS_HEADERS)


@view_config(context=HTTPException)
@notfound_view_config(append_slash=HTTPMovedPermanently)
@notfound_view_config(path_info=JSON_REGEX, append_slash=False)
@forbidden_view_config(path_info=SIMPLE_PATH.pattern)
@exception_view_config(PredicateMismatch, path_info=SIMPLE_PATH.pattern)
def httpexception_view(exc, request):
    if _is_simple_error(request, exc):
        # Preserve the exception's detail for the Simple API response subscriber.
        return exc

    # If this is a 404 for a Project, provide the project name requested
    # There is no context when the exception was raised during traversal.
    context = getattr(request, "context", None)
    if isinstance(context, Project):
        project_name = context.name
    elif isinstance(context, ProjectFactory):
        project_name = request.matchdict.get("name")
    else:
        project_name = None

    # This special case exists for the easter egg that appears on the 404
    # response page. We don't generally allow youtube embeds, but we make an
    # except for this one.
    if isinstance(exc, HTTPNotFound):
        request.find_service(name="csp").merge(
            {
                "frame-src": ["https://www.youtube-nocookie.com"],
                "script-src": ["https://www.youtube.com", "https://s.ytimg.com"],
            }
        )
    try:
        if isinstance(exc, HTTPNotFound) and json_path.match(request.path):
            response = HTTPNotFound(
                body='{"message": "Not Found"}',
                charset="utf-8",
                content_type="application/json",
            )
        else:
            response = render_to_response(
                f"{exc.status_code}.html",
                {"project_name": project_name},
                request=request,
            )
    except LookupError:
        # We don't have a customized template for this error, so we'll just let
        # the default happen instead.
        return exc

    # Copy over the important values from our HTTPException to our new response
    # object.
    response.status = exc.status
    response.headers.extend(
        (k, v) for k, v in exc.headers.items() if k not in response.headers
    )
    response.headers.extend(_CORS_HEADERS)

    return response


@forbidden_view_config()
@exception_view_config(PredicateMismatch)
def forbidden(exc, request):
    # If the forbidden error is because the user isn't logged in, then we'll
    # redirect them to the log in page.
    if request.user is None:
        url = request.route_url(
            "accounts.login", _query={REDIRECT_FIELD_NAME: request.path_qs}
        )
        return HTTPSeeOther(url)

    # Check if the error has a "result" attribute and if it is a WarehouseDenied
    if hasattr(exc, "result") and isinstance(exc.result, WarehouseDenied):
        # If the forbidden error is because the user does not have a verified
        # email address, redirect them to their account page for email verification.
        if exc.result.reason == "unverified_email":
            request.session.flash(
                request._(
                    "You must verify your **primary** email address before you "
                    "can perform this action."
                ),
                queue="error",
            )
            url = request.route_url(
                "manage.unverified-account",
                _query={REDIRECT_FIELD_NAME: request.path_qs},
            )
            return HTTPSeeOther(url)

        # If the forbidden error is because the user doesn't have 2FA enabled, we'll
        # redirect them to the 2FA page
        if exc.result.reason == "manage_2fa_required":
            request.session.flash(
                request._(
                    "Two-factor authentication must be enabled on your account to "
                    "perform this action."
                ),
                queue="error",
            )
            url = request.route_url(
                "manage.account.two-factor",
                _query={REDIRECT_FIELD_NAME: request.path_qs},
            )
            return HTTPSeeOther(url)

    # If we've reached here, then the user is logged in and they are genuinely
    # not allowed to access this page.
    return httpexception_view(exc, request)


@forbidden_view_config(path_info=r"^/_includes/")
@exception_view_config(PredicateMismatch, path_info=r"^/_includes/")
def forbidden_include(exc, request):
    # If the forbidden error is for a client-side-include, just return an empty
    # response instead of redirecting
    return HTTPForbidden()


# The API's paths. Errors there are RFC 9457 problem details bodies, except
# those from tweens above the exception views (such as a malformed URL) and
# uncaught exceptions, which keep the server's own responses.
API_PATH = r"^/(danger-)?api/"
# Headers a problem details body keeps from the error it replaces.
_PROBLEM_KEEPS_HEADERS = ("Allow", "Retry-After", "WWW-Authenticate")


@forbidden_view_config(path_info=API_PATH)
@exception_view_config(PredicateMismatch, path_info=API_PATH)
def forbidden_api(
    exc: HTTPForbidden | PredicateMismatch, request: Request
) -> HTTPForbidden:
    # If the forbidden error is for an API endpoint, return a JSON response
    # instead of redirecting
    return problem(HTTPForbidden, "Access was denied to this resource.")


@exception_view_config(RequestValidationError, path_info=API_PATH)
@exception_view_config(ResponseValidationError, path_info=API_PATH)
def api_validation_error(
    exc: RequestValidationError | ResponseValidationError, request: Request
) -> HTTPBadRequest | HTTPInternalServerError:
    """
    pyramid_openapi3's validation errors, logged as the library's own view
    logs them. The security policy denies a request without a valid API
    token before validation runs, so a request error is always a 400.
    """
    if isinstance(exc, ResponseValidationError):
        # Our fault, not the caller's; the errors are for us.
        logger.error(exc)
        return problem(HTTPInternalServerError, "The response failed validation.")

    logger.warning(exc)
    extract_errors = request.registry.settings["pyramid_openapi3_extract_errors"]
    errors = list(extract_errors(request, exc.errors))
    return problem(HTTPBadRequest, "The request failed validation.", errors=errors)


@notfound_view_config(path_info=API_PATH, append_slash=HTTPMovedPermanently)
@exception_view_config(HTTPError, path_info=API_PATH)
@exception_view_config(DatabaseNotAvailableError, path_info=API_PATH)
def api_error(
    exc: HTTPError | DatabaseNotAvailableError, request: Request
) -> HTTPError:
    """Any other API error, such as an unknown path or project, as problem details."""
    response: HTTPError
    if isinstance(exc, DatabaseNotAvailableError):
        response = problem(HTTPServiceUnavailable, HTTPServiceUnavailable.explanation)
    elif exc.content_type == PROBLEM_CONTENT_TYPE:
        response = exc
    else:
        # Not exc.detail: Pyramid puts the path, or debug output, there.
        response = problem(
            status_map[exc.code],
            exc.explanation,
            headers={
                name: exc.headers[name]
                for name in _PROBLEM_KEEPS_HEADERS
                if name in exc.headers
            },
        )
    # As httpexception_view adds to the errors this view takes over.
    response.headers.extend(_CORS_HEADERS)
    return response


@view_config(context=DatabaseNotAvailableError)
def service_unavailable(exc, request):
    return httpexception_view(HTTPServiceUnavailable(), request)


@view_config(
    route_name="favicon.ico",
    decorator=[
        cache_control(365 * 24 * 60 * 60),  # 1 year
    ],
)
def favicon(request: Request) -> FileResponse:
    """
    Return static favicon.ico file

    The favicon path is not known, static files are compressed into a dist/ directory.
    """
    favicon_filename = Path(
        request.static_path("warehouse:static/dist/images/favicon.ico")
    ).name
    favicon_path = (
        Path(__file__).parent / "static" / "dist" / "images" / favicon_filename
    )

    request.response.content_type = "image/x-icon"
    return FileResponse(favicon_path, request=request)


@view_config(
    route_name="robots.txt",
    renderer="warehouse:templates/robots.txt",
    decorator=[
        cache_control(1 * 24 * 60 * 60),  # 1 day
        origin_cache(
            1 * 24 * 60 * 60,  # 1 day
            stale_while_revalidate=6 * 60 * 60,  # 6 hours
            stale_if_error=1 * 24 * 60 * 60,  # 1 day
        ),
    ],
)
def robotstxt(request):
    request.response.content_type = "text/plain"
    return {}


@view_config(
    route_name="funding-manifest-urls",
    decorator=[
        cache_control(1 * 24 * 60 * 60),  # 1 day
        origin_cache(
            1 * 24 * 60 * 60,  # 1 day
            stale_while_revalidate=6 * 60 * 60,  # 6 hours
            stale_if_error=1 * 24 * 60 * 60,  # 1 day
        ),
    ],
)
def funding_manifest_urls(request):
    return Response(
        "https://www.python.org/funding.json",
        content_type="text/plain",
        charset="utf-8",
    )


@view_config(
    route_name="security-txt",
    decorator=[
        cache_control(1 * 24 * 60 * 60),  # 1 day
        origin_cache(
            1 * 24 * 60 * 60,  # 1 day
            stale_while_revalidate=6 * 60 * 60,  # 6 hours
            stale_if_error=1 * 24 * 60 * 60,  # 1 day
        ),
    ],
)
def securitytxt(request):
    # Calculate expiration date (1 year from now)
    expires = datetime.now(UTC) + timedelta(days=365)
    expires_str = expires.strftime("%Y-%m-%dT%H:%M:%S.000Z")

    # Build dynamic URLs
    canonical_url = request.route_url("security-txt")
    policy_url = request.route_url("security")

    content = f"""\
Contact: mailto:security@pypi.org
Expires: {expires_str}
Preferred-Languages: en
Canonical: {canonical_url}
Policy: {policy_url}
"""
    return Response(
        content,
        content_type="text/plain",
        charset="utf-8",
    )


@view_config(
    route_name="opensearch.xml",
    renderer="warehouse:templates/opensearch.xml",
    decorator=[
        cache_control(1 * 24 * 60 * 60),  # 1 day
        origin_cache(
            1 * 24 * 60 * 60,  # 1 day
            stale_while_revalidate=6 * 60 * 60,  # 6 hours
            stale_if_error=1 * 24 * 60 * 60,  # 1 day
        ),
    ],
)
def opensearchxml(request):
    request.response.content_type = "text/xml"
    return {}


@view_config(
    route_name="index",
    renderer="warehouse:templates/index.html",
    decorator=[
        origin_cache(
            1 * 60 * 60,  # 1 hour
            stale_while_revalidate=10 * 60,  # 10 minutes
            stale_if_error=1 * 24 * 60 * 60,  # 1 day
            keys=["all-projects"],
        )
    ],
    has_translations=True,
)
def index(request):
    counts = dict(
        request.db.query(RowCount.table_name, RowCount.count)
        .filter(
            RowCount.table_name.in_(
                [
                    Project.__tablename__,
                    Release.__tablename__,
                    File.__tablename__,
                    User.__tablename__,
                ]
            )
        )
        .all()
    )

    return {
        "num_projects": counts.get(Project.__tablename__, 0),
        "num_releases": counts.get(Release.__tablename__, 0),
        "num_files": counts.get(File.__tablename__, 0),
        "num_users": counts.get(User.__tablename__, 0),
    }


@view_config(
    route_name="locale",
    request_method="GET",
    request_param=SetLocaleForm.__params__,
    uses_session=True,
)
def locale(request):
    try:
        form = SetLocaleForm(MultiDict({"locale_id": request.GET.getone("locale_id")}))
    except KeyError:
        raise HTTPBadRequest("Invalid amount of locale_id parameters provided")

    redirect_to = request.referer
    if not is_safe_url(redirect_to, host=request.host):
        redirect_to = request.route_path("index")
    resp = HTTPSeeOther(redirect_to)

    if form.validate():
        # Build a localizer for the locale we're about to switch to. This will
        # happen automatically once the cookie is set, but if we want the flash
        # message indicating success to be in the new language as well, we need
        # to do it here.
        tdirs = request.registry.queryUtility(ITranslationDirectories)
        _ = make_localizer(form.locale_id.data, tdirs).translate
        request.session.flash(_("Locale updated"), queue="success")
        resp.set_cookie(LOCALE_ATTR, form.locale_id.data)

    return resp


@view_config(
    route_name="classifiers",
    renderer="warehouse:templates/pages/classifiers.html",
    has_translations=True,
)
def list_classifiers(request):
    return {"classifiers": sorted_classifiers}


@view_config(
    route_name="search",
    renderer="warehouse:templates/search/results.html",
    decorator=[
        origin_cache(
            1 * 60 * 60,  # 1 hour
            stale_if_error=1 * 24 * 60 * 60,  # 1 day
            keys=["all-projects"],
        )
    ],
    has_translations=True,
)
def search(request):
    ratelimiter = request.find_service(IRateLimiter, name="search", context=None)
    metrics = request.find_service(IMetricsService, context=None)

    ratelimiter.hit(request.remote_addr)
    record_rate_limit(
        request,
        "search",
        ratelimiter,
        identifiers=(request.remote_addr,),
        partition_key="ip",
    )
    if not ratelimiter.test(request.remote_addr):
        metrics.increment("warehouse.search.ratelimiter.exceeded")
        message = (
            "Your search query could not be performed because there were too "
            "many requests by the client."
        )
        _resets_in = ratelimiter.resets_in(request.remote_addr)
        if _resets_in is not None:
            _resets_in = max(1, int(_resets_in.total_seconds()))
            message += f" Limit may reset in {_resets_in} seconds."
        raise HTTPTooManyRequests(message)
    metrics.increment("warehouse.search.ratelimiter.hit")

    querystring = request.params.get("q", "").replace("'", '"')
    # Bail early for really long queries before ES raises an error
    if len(querystring) > 1000:
        metrics.increment("warehouse.views.search.error", tags=["error:query_too_long"])
        raise HTTPRequestEntityTooLarge("Query string too long.")

    order = request.params.get("o", "")
    classifiers = request.params.getall("c")
    query = get_opensearch_query(request.opensearch, querystring, order, classifiers)

    try:
        page_num = int(request.params.get("page", 1))
    except ValueError:
        raise HTTPBadRequest("'page' must be an integer.")

    try:
        page = OpenSearchPage(
            query, page=page_num, url_maker=paginate_url_factory(request)
        )
    except opensearchpy.TransportError:
        metrics.increment("warehouse.views.search.error")
        raise HTTPServiceUnavailable

    if page.page_count and page_num > page.page_count:
        raise HTTPNotFound

    available_filters = collections.defaultdict(list)

    classifiers_q = (
        request.db.query(Classifier)
        .with_entities(Classifier.classifier)
        .filter(
            exists(ReleaseClassifiers.trove_id).where(
                ReleaseClassifiers.trove_id == Classifier.id
            ),
            Classifier.classifier.notin_(deprecated_classifiers.keys()),
        )
        .order_by(
            expression.case(
                {c: i for i, c in enumerate(sorted_classifiers)},
                value=Classifier.classifier,
            )
        )
    )

    for cls in classifiers_q:
        first, *_ = cls.classifier.split(" :: ")
        available_filters[first].append(cls.classifier)

    def filter_key(item):
        try:
            return 0, SEARCH_FILTER_ORDER.index(item[0]), item[0]
        except ValueError:
            return 1, 0, item[0]

    def form_filters_tree(split_list):
        """
        Takes a list of lists, each of them containing a filter and
        one of its children.
        Returns a dictionary, each key being a filter and each value being
        the filter's children.
        """
        d: dict[str, dict] = {}
        for list_ in split_list:
            current_level = d
            for part in list_:
                if part not in current_level:
                    current_level[part] = {}
                current_level = current_level[part]
        return d

    def process_available_filters():
        """
        Processes available filters and returns a list of dictionaries.
        The value of a key in the dictionary represents its children
        """
        sorted_filters = sorted(available_filters.items(), key=filter_key)
        output = []
        for f in sorted_filters:
            classifier_list = f[1]
            split_list = [i.split(" :: ") for i in classifier_list]
            tree = form_filters_tree(split_list)
            output.append(tree)
        return output

    metrics = request.find_service(IMetricsService, context=None)
    metrics.histogram("warehouse.views.search.results", page.item_count)

    return {
        "page": page,
        "term": querystring,
        "order": order,
        "available_filters": process_available_filters(),
        "applied_filters": request.params.getall("c"),
    }


@view_config(
    route_name="stats",
    renderer="warehouse:templates/pages/stats.html",
    decorator=[
        add_vary("Accept"),
        cache_control(1 * 24 * 60 * 60),  # 1 day
        origin_cache(
            1 * 24 * 60 * 60,  # 1 day
            stale_while_revalidate=1 * 24 * 60 * 60,  # 1 day
            stale_if_error=1 * 24 * 60 * 60,  # 1 day
        ),
    ],
    has_translations=True,
)
@view_config(
    route_name="stats.json",
    renderer="json",
    decorator=[
        add_vary("Accept"),
        cache_control(1 * 24 * 60 * 60),  # 1 day
        origin_cache(
            1 * 24 * 60 * 60,  # 1 day
            stale_while_revalidate=1 * 24 * 60 * 60,  # 1 day
            stale_if_error=1 * 24 * 60 * 60,  # 1 day
        ),
    ],
    accept="application/json",
)
def stats(request):
    total_size = int(request.db.query(func.sum(Project.total_size)).first()[0])
    top_100_packages = (
        request.db.query(Project)
        .with_entities(Project.name, Project.total_size)
        .order_by(Project.total_size.desc().nullslast())
        .limit(100)
        .all()
    )
    # Move top packages into a dict to make JSON more self describing
    top_packages = {
        pkg_name: {"size": int(pkg_bytes) if pkg_bytes is not None else 0}
        for pkg_name, pkg_bytes in top_100_packages
    }

    return {"total_packages_size": total_size, "top_packages": top_packages}


@view_defaults(
    route_name="security-key-giveaway",
    renderer="warehouse:templates/pages/security-key-giveaway.html",
    uses_session=True,
    has_translations=True,
    require_csrf=True,
    require_methods=False,
)
class SecurityKeyGiveaway:
    def __init__(self, request):
        self.request = request

    @property
    def default_response(self):
        return {}

    @view_config(request_method="GET")
    def security_key_giveaway(self):
        return self.default_response


@view_config(
    route_name="includes.current-user-indicator",
    renderer="warehouse:templates/includes/current-user-indicator.html",
    uses_session=True,
    has_translations=True,
)
def current_user_indicator(request):
    return {}


@view_config(
    route_name="includes.flash-messages",
    renderer="warehouse:templates/includes/flash-messages.html",
    uses_session=True,
    has_translations=True,
)
def flash_messages(request):
    return {}


@view_config(
    route_name="includes.session-notifications",
    renderer="warehouse:templates/includes/session-notifications.html",
    uses_session=True,
    has_translations=True,
)
def session_notifications(request):
    return {}


@view_config(
    route_name="includes.sidebar-sponsor-logo",
    renderer="warehouse:templates/includes/sidebar-sponsor-logo.html",
    uses_session=False,
    has_translations=False,
    decorator=[
        cache_control(30),  # 30 seconds
    ],
)
def sidebar_sponsor_logo(request):
    return {}


@view_config(route_name="health", renderer="string")
def health(request):
    # This will ensure that we can access the database and run queries against
    # it without doing anything that will take a lock or block other queries.
    request.db.execute(text("SELECT 1"))

    # Nothing will actually check this, but it's a little nicer to have
    # something to return besides an empty body.
    return "OK"


@view_config(route_name="force-status")
def force_status(request):
    try:
        raise exception_response(int(request.matchdict["status"]))
    except KeyError:
        raise exception_response(404) from None
