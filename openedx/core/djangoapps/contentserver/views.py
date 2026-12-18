"""
Views for serving course assets.

For historical reasons, this is just one view that matches to three different URL patterns, and then has to
re-parse the URL to determine which pattern is in effect. We should probably
have 3 views as entry points.
"""
import datetime
import hashlib
import logging

from django.conf import settings
from django.http import (
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseForbidden,
    HttpResponseNotFound,
    HttpResponseNotModified,
    HttpResponsePermanentRedirect
)
from django.views.decorators.http import require_safe
from edx_django_utils.monitoring import set_custom_attribute
from opaque_keys import InvalidKeyError
from opaque_keys.edx.locator import AssetLocator

from common.djangoapps.student.auth import has_studio_read_access
from common.djangoapps.student.models import CourseEnrollment
from openedx.core.djangoapps.header_control import force_header_for_response
from openedx.core.djangoapps.waffle_utils import CourseWaffleFlag
from xmodule.assetstore.assetmgr import AssetManager
from xmodule.contentstore.content import XASSET_LOCATION_TAG, StaticContent
from xmodule.exceptions import NotFoundError
from xmodule.modulestore import InvalidLocationError
from xmodule.modulestore.exceptions import ItemNotFoundError
from xmodule.util.sandboxing import course_code_library_asset_name

from .caching import get_cached_content, set_cached_content
from .models import CdnUserAgentsConfig, CourseAssetCacheTtlConfig


@require_safe
def course_assets_view(request):
    """
    Serve course assets to end users. Colloquially referred to as "contentserver."
    """
    return process_request(request)


log = logging.getLogger(__name__)

# TODO: Soon as we have a reasonable way to serialize/deserialize AssetKeys, we need
# to change this file so instead of using course_id_partial, we're just using asset keys

HTTP_DATE_FORMAT = "%a, %d %b %Y %H:%M:%S GMT"


def is_asset_request(request):
    """Determines whether the given request is an asset request"""
    # Don't change this without updating urls.py! See docstring of views.py.
    return (
        request.path.startswith('/' + XASSET_LOCATION_TAG + '/')
        or
        request.path.startswith('/' + AssetLocator.CANONICAL_NAMESPACE)
        or
        StaticContent.is_versioned_asset_path(request.path)
    )


# pylint: disable=too-many-statements
def process_request(request):
    """Process the given request"""
    asset_path = request.path

    if is_asset_request(request):
        # Make sure we can convert this request into a location.
        if AssetLocator.CANONICAL_NAMESPACE in asset_path:
            asset_path = asset_path.replace('block/', 'block@', 1)

        # If this is a versioned request, pull out the digest and chop off the prefix.
        requested_digest = None
        if StaticContent.is_versioned_asset_path(asset_path):
            requested_digest, asset_path = StaticContent.parse_versioned_asset_path(asset_path)

        # Make sure we have a valid location value for this asset.
        try:
            loc = StaticContent.get_location_from_path(asset_path)
        except (InvalidLocationError, InvalidKeyError):
            return HttpResponseBadRequest()

        # Attempt to load the asset to make sure it exists, and grab the asset digest
        # if we're able to load it.
        actual_digest = None
        try:
            content = load_asset_from_location(loc)
            actual_digest = getattr(content, "content_digest", None)
        except (ItemNotFoundError, NotFoundError):
            return HttpResponseNotFound()

        # If this was a versioned asset, and the digest doesn't match, redirect
        # them to the actual version.
        if requested_digest is not None and actual_digest is not None and (actual_digest != requested_digest):
            actual_asset_path = StaticContent.add_version_to_asset_path(asset_path, actual_digest)
            return HttpResponsePermanentRedirect(actual_asset_path)

        # Set the basics for this request. Make sure that the course key for this
        # asset has a run, which old-style courses do not.  Otherwise, this will
        # explode when the key is serialized to be sent to NR.
        safe_course_key = loc.course_key
        if safe_course_key.run is None:
            safe_course_key = safe_course_key.replace(run='only')

        set_custom_attribute('course_id', safe_course_key)
        set_custom_attribute('org', loc.org)
        set_custom_attribute('contentserver.path', loc.path)

        # Figure out if this is a CDN using us as the origin.
        is_from_cdn = is_cdn_request(request)
        set_custom_attribute('contentserver.from_cdn', is_from_cdn)

        # Check if this content is locked or not.
        locked = is_content_locked(content)
        set_custom_attribute('contentserver.locked', locked)

        # Check that user has access to the content.
        if not is_user_authorized(request, content, loc):
            return HttpResponseForbidden('Unauthorized')

        # Work out the security headers first: they are part of the asset's ETag, so a
        # change of policy counts as a change of the asset (see ``asset_etag``).
        security_headers = asset_security_headers(content.content_type, safe_course_key)
        # .. custom_attribute_name: contentserver.csp_sandboxed
        # .. custom_attribute_description: True if the asset response (200, 206 or 304) carries
        #   the Content-Security-Policy sandbox; False if its type is exempt or the
        #   course_assets.allow_unsafe_asset_rendering flag is on for the course.
        set_custom_attribute('contentserver.csp_sandboxed', 'Content-Security-Policy' in security_headers)

        # Figure out if the client sent us a conditional request, and let them know
        # if this asset has changed since then.
        last_modified_at_str = content.last_modified_at.strftime(HTTP_DATE_FORMAT)
        etag = asset_etag(last_modified_at_str, security_headers)
        if is_not_modified(request, etag, last_modified_at_str, security_headers):
            response = HttpResponseNotModified()
            apply_asset_headers(response, security_headers, etag)
            set_caching_headers(content, loc, response)
            return response

        # *** File streaming within a byte range ***
        # If a Range is provided, parse Range attribute of the request
        # Add Content-Range in the response if Range is structurally correct
        # Request -> Range attribute structure: "Range: bytes=first-[last]"
        # Response -> Content-Range attribute structure: "Content-Range: bytes first-last/totalLength"
        # http://www.w3.org/Protocols/rfc2616/rfc2616-sec14.html#sec14.35
        response = None
        if request.META.get('HTTP_RANGE'):
            # If we have a StaticContent, get a StaticContentStream.  Can't manipulate the bytes otherwise.
            if isinstance(content, StaticContent):
                content = AssetManager.find(loc, as_stream=True)

            header_value = request.META['HTTP_RANGE']
            try:
                unit, ranges = parse_range_header(header_value, content.length)
            except ValueError as exception:
                # If the header field is syntactically invalid it should be ignored.
                log.exception(
                    "%s in Range header: %s for content: %s",
                    str(exception), header_value, str(loc)
                )
            else:
                if unit != 'bytes':
                    # Only accept ranges in bytes
                    log.warning("Unknown unit in Range header: %s for content: %s", header_value, str(loc))
                elif len(ranges) > 1:
                    # According to Http/1.1 spec content for multiple ranges should be sent as a multipart message.
                    # http://www.w3.org/Protocols/rfc2616/rfc2616-sec14.html#sec14.16
                    # But we send back the full content.
                    log.warning(
                        "More than 1 ranges in Range header: %s for content: %s", header_value, str(loc)
                    )
                else:
                    first, last = ranges[0]

                    if 0 <= first <= last < content.length:
                        # If the byte range is satisfiable
                        response = HttpResponse(content.stream_data_in_range(first, last))
                        response['Content-Range'] = 'bytes {first}-{last}/{length}'.format(
                            first=first, last=last, length=content.length
                        )
                        response['Content-Length'] = str(last - first + 1)
                        response.status_code = 206  # Partial Content

                        set_custom_attribute('contentserver.ranged', True)
                    else:
                        log.warning(
                            "Cannot satisfy ranges in Range header: %s for content: %s",
                            header_value, str(loc)
                        )
                        return HttpResponse(status=416)  # Requested Range Not Satisfiable

        # If Range header is absent or syntactically invalid return a full content response.
        if response is None:
            response = HttpResponse(content.stream_data())
            response['Content-Length'] = content.length

        set_custom_attribute('contentserver.content_len', content.length)
        set_custom_attribute('contentserver.content_type', content.content_type)

        # "Accept-Ranges: bytes" tells the user that only "bytes" ranges are allowed
        response['Accept-Ranges'] = 'bytes'
        response['Content-Type'] = content.content_type
        response['X-Frame-Options'] = 'ALLOW'
        apply_asset_headers(response, security_headers, etag)

        # Set any caching headers, and do any response cleanup needed.  Based on how much
        # middleware we have in place, there's no easy way to use the built-in Django
        # utilities and properly sanitize and modify a response to ensure that it is as
        # cacheable as possible, which is why we do it ourselves.
        set_caching_headers(content, loc, response)

        return response


def asset_security_headers(content_type, course_key):
    """
    Return the security headers to send on a course asset, as a dict.

    Course assets are served under a Content-Security-Policy sandbox.
    ``sandbox`` is a document directive: it only takes effect when the asset
    is loaded as a document -- a top-level navigation to the asset URL, or an
    <iframe>/<object>/<embed> -- which are exactly the contexts where an
    uploaded HTML or SVG file would otherwise execute script in the Studio/LMS
    origin. There the asset is placed in an opaque origin, so it cannot read
    the session, the CSRF cookie, or the parent page. See
    ``asset_sandbox_policy`` for which types are exempt and why. The
    ``course_assets.allow_unsafe_asset_rendering`` flag disables this
    per-course for content that must be migrated first.
    """
    if ALLOW_UNSAFE_ASSET_RENDERING.is_enabled(course_key):
        return {}
    # The stored Content-Type is whatever the uploader sent, so never let the
    # browser second-guess it (e.g. sniff a mislabelled file as HTML). This is
    # behind the same flag because it also stops a mislabelled .js/.css asset
    # (e.g. stored as text/plain) from loading via <script>/<link>.
    headers = {'X-Content-Type-Options': 'nosniff'}
    sandbox_policy = asset_sandbox_policy(content_type)
    if sandbox_policy:
        headers['Content-Security-Policy'] = sandbox_policy
    return headers


def asset_etag(last_modified_at_str, security_headers):
    """
    Return a strong ETag for an asset that covers its content AND its security headers.

    A browser that revalidates a cached asset and gets a 304 keeps the headers it
    stored with that asset; a 304 can add or update headers but cannot remove them.
    So if the ETag only tracked the content, flipping the sandbox flag (or a course
    override) would never reach browsers that already cached the asset: they would
    keep the old, unsandboxed headers after a cutover, or the sandboxed ones after a
    rollback, for as long as the file is unchanged. Folding the headers into the ETag
    makes any policy change a cache miss, so the browser gets a full 200 with the
    current headers within one cache TTL.
    """
    parts = [last_modified_at_str] + [f'{name}: {value}' for name, value in sorted(security_headers.items())]
    digest = hashlib.sha256('\n'.join(parts).encode('utf-8')).hexdigest()[:32]
    return f'"{digest}"'


def is_not_modified(request, etag, last_modified_at_str, security_headers):
    """
    Return True if the client's cached copy of the asset is still current.

    ``If-None-Match`` takes precedence over ``If-Modified-Since`` (RFC 9110 13.2.2).
    Copies cached before assets carried an ETag only send ``If-Modified-Since``.
    Those copies were stored without any security headers, so they are only still
    current while no security headers apply; otherwise they get a full response.
    """
    if_none_match = request.META.get('HTTP_IF_NONE_MATCH')
    if if_none_match is not None:
        if if_none_match.strip() == '*':
            return True
        # Weak comparison: a proxy that compresses the body may have weakened the ETag.
        client_etags = {tag.strip().removeprefix('W/') for tag in if_none_match.split(',')}
        return etag in client_etags
    if_modified_since = request.META.get('HTTP_IF_MODIFIED_SINCE')
    return if_modified_since == last_modified_at_str and not security_headers


def apply_asset_headers(response, security_headers, etag):
    """Set the asset's security headers and ETag on a 200, 206 or 304 response."""
    for name, value in security_headers.items():
        response[name] = value
    response['ETag'] = etag


def set_caching_headers(content, location, response):
    """
    Sets caching headers based on whether or not the asset is restricted.
    """
    is_locked = getattr(content, "locked", False)
    is_pylib = location.path == course_code_library_asset_name()

    # All classes of asset that have any kind of access control should be marked
    # as non-cacheable.
    is_restricted = is_locked or is_pylib

    # We want to signal to the end user's browser, and to any intermediate proxies/caches,
    # whether or not this asset is cacheable.  If we have a TTL configured, we inform the
    # caller, for unlocked assets, how long they are allowed to cache it.  Since locked
    # assets should be restricted to enrolled students, we simply send headers that
    # indicate there should be no caching whatsoever.
    cache_ttl = CourseAssetCacheTtlConfig.get_cache_ttl()
    if cache_ttl > 0 and not is_restricted:
        set_custom_attribute('contentserver.cacheable', True)

        response['Expires'] = get_expiration_value(datetime.datetime.utcnow(), cache_ttl)
        response['Cache-Control'] = "public, max-age={ttl}, s-maxage={ttl}".format(ttl=cache_ttl)
    elif is_restricted:
        set_custom_attribute('contentserver.cacheable', False)

        response['Cache-Control'] = "private, no-cache, no-store"

    response['Last-Modified'] = content.last_modified_at.strftime(HTTP_DATE_FORMAT)

    # Force the Vary header to only vary responses on Origin, so that XHR and browser requests get cached
    # separately and don't screw over one another. i.e. a browser request that doesn't send Origin, and
    # caches a version of the response without CORS headers, in turn breaking XHR requests.
    force_header_for_response(response, 'Vary', 'Origin')


@staticmethod
def is_cdn_request(request):
    """
    Attempts to determine whether or not the given request is coming from a CDN.

    Currently, this is a static check because edx.org only uses CloudFront, but may
    be expanded in the future.
    """
    cdn_user_agents = CdnUserAgentsConfig.get_cdn_user_agents()
    user_agent = request.META.get('HTTP_USER_AGENT', '')
    if user_agent in cdn_user_agents:
        # This is a CDN request.
        return True

    return False


@staticmethod
def get_expiration_value(now, cache_ttl):
    """Generates an RFC1123 datetime string based on a future offset."""
    expire_dt = now + datetime.timedelta(seconds=cache_ttl)
    return expire_dt.strftime(HTTP_DATE_FORMAT)


def is_content_locked(content):
    """
    Determines whether or not the given content is locked.
    """
    return bool(getattr(content, "locked", False))


# .. toggle_name: course_assets.allow_download_code_library
# .. toggle_implementation: CourseWaffleFlag
# .. toggle_default: False
# .. toggle_description: Whether to allow learners to download the course code library
#   that is used for custom Python-graded problem blocks. (This is conventionally
#   ``python_lib.zip``, but configurable with Django setting ``PYTHON_LIB_FILENAME``).
#   This file may contain custom grading code or problem answers that should not be
#   revealed to learners.
# .. toggle_warning: This flag is only intended as a temporary override for use
#   in rollout, to be removed before Ulmo. Courses that rely on learners being able
#   to download the code library should find an alternative workflow, or the toggle
#   should be re-documented as permanent.
# .. toggle_use_cases: temporary
# .. toggle_creation_date: 2025-05-01
# .. toggle_target_removal_date: 2025-10-01
COURSE_CODE_LIBRARY_DOWNLOAD_ALLOWED = CourseWaffleFlag(
    'course_assets.allow_download_code_library', module_name=__name__,
)


# .. toggle_name: course_assets.allow_unsafe_asset_rendering
# .. toggle_implementation: CourseWaffleFlag
# .. toggle_default: False
# .. toggle_description: When enabled for a course, allows that course's uploaded
#   assets to be served WITHOUT the ``Content-Security-Policy`` sandbox and
#   ``X-Content-Type-Options: nosniff`` headers. By default (flag off) the
#   contentserver sandboxes every course asset whose type is not in
#   COURSE_ASSET_SANDBOX_EXEMPT_TYPES, using COURSE_ASSET_SANDBOX_POLICY, so an uploaded
#   asset (for example an HTML or SVG file with embedded scripts) is loaded in an
#   opaque origin and cannot use the viewer's Studio/LMS session, preventing stored
#   XSS and privilege escalation via uploaded assets.
#   Enable this flag for a specific course only as a temporary measure if that
#   course has legitimate asset content that breaks under sandboxing, until the
#   content can be migrated to a safer authoring mechanism.
# .. toggle_warning: Enabling this re-exposes the course to stored XSS via
#   uploaded assets. Prefer migrating the offending content over enabling it.
# .. toggle_use_cases: open_edx
# .. toggle_creation_date: 2026-09-02
ALLOW_UNSAFE_ASSET_RENDERING = CourseWaffleFlag(
    'course_assets.allow_unsafe_asset_rendering', module_name=__name__,
)

# .. setting_name: COURSE_ASSET_SANDBOX_POLICY
# .. setting_default: 'sandbox allow-scripts allow-forms allow-popups allow-popups-to-escape-sandbox
#   allow-modals allow-downloads'
# .. setting_description: Content-Security-Policy sent on course assets that are not in
#   COURSE_ASSET_SANDBOX_EXEMPT_TYPES. It must start with ``sandbox`` and must never include
#   ``allow-same-origin`` (an unsafe value is ignored and the default used): the opaque origin
#   is what stops an uploaded file from using the viewer's Studio/LMS session
#   (GHSA-c6xg-fh3c-vvhh). Scripts may run, so interactive HTML (simulations, JSInput problems
#   in JSChannel mode) keeps working; a bare ``sandbox`` is stricter and also blocks those.
DEFAULT_ASSET_SANDBOX_POLICY = (
    'sandbox allow-scripts allow-forms allow-popups allow-popups-to-escape-sandbox '
    'allow-modals allow-downloads'
)

# .. setting_name: COURSE_ASSET_SANDBOX_EXEMPT_TYPES
# .. setting_default: application/pdf plus raster image, audio, video and font types
# .. setting_description: Content types served without the sandbox policy. This is an
#   allowlist, because the type is uploader-controlled: anything not listed (HTML, SVG, XML,
#   empty, unknown, or creatively spelled types) stays sandboxed. Entries are compared with
#   the asset's type lowercased and without parameters, so list them that way (``image/heic``,
#   not ``Image/HEIC; q=1``). Only image (except SVG), audio, video, font and PDF types can be
#   exempted; an asset of any other listed type stays sandboxed and an error is logged. PDF
#   is exempt because
#   Chrome's PDF viewer refuses to render a sandboxed PDF document, which broke tens of
#   thousands of course PDF links and embeds when the sandbox was first applied to all types.
DEFAULT_ASSET_SANDBOX_EXEMPT_TYPES = frozenset({
    'application/pdf', 'application/x-pdf',
    'image/png', 'image/jpeg', 'image/pjpeg', 'image/gif', 'image/webp', 'image/avif', 'image/bmp',
    'image/x-icon', 'image/vnd.microsoft.icon', 'image/tiff',
    'audio/mpeg', 'audio/mp3', 'audio/mp4', 'audio/x-m4a', 'audio/wav', 'audio/x-wav', 'audio/ogg', 'audio/webm',
    'video/mp4', 'video/webm', 'video/ogg', 'video/quicktime',
    'font/woff', 'font/woff2', 'font/ttf', 'font/otf', 'application/font-woff',
})


# Only these kinds of type may ever be exempted from the sandbox, whatever
# COURSE_ASSET_SANDBOX_EXEMPT_TYPES says: none of them can run script as a document.
_EXEMPTABLE_TYPE_PREFIXES = ('image/', 'audio/', 'video/', 'font/')
_EXEMPTABLE_TYPES = frozenset({'application/pdf', 'application/x-pdf', 'application/font-woff'})
_NEVER_EXEMPT_TYPES = frozenset({'image/svg+xml'})


# Bad asset CSP settings already logged by this process. The safe fallback still runs on
# every request, but assets are among the busiest URLs, so each bad value is logged once
# instead of on every hit.
_LOGGED_SETTING_ERRORS = set()


def _log_setting_error_once(message, value):
    """Log ``message % value`` at error level the first time this process sees ``value``."""
    key = (message, value if isinstance(value, str) else repr(value))
    if key in _LOGGED_SETTING_ERRORS:
        return
    _LOGGED_SETTING_ERRORS.add(key)
    log.error(message, value)


def _is_exemptable_type(content_type):
    """Return True if ``content_type`` is inert enough to be served without the sandbox."""
    if content_type in _NEVER_EXEMPT_TYPES:
        return False
    return content_type in _EXEMPTABLE_TYPES or content_type.startswith(_EXEMPTABLE_TYPE_PREFIXES)


def _is_safe_sandbox_policy(policy):
    """
    Return True if ``policy`` still gives the asset an opaque origin: a ``sandbox``
    directive without ``allow-same-origin``, and no other directives that could undo it.
    """
    if not isinstance(policy, str):
        return False
    tokens = policy.strip().lower().split()
    return bool(tokens) and tokens[0] == 'sandbox' and ';' not in policy and 'allow-same-origin' not in tokens


def configured_sandbox_policy():
    """
    Return COURSE_ASSET_SANDBOX_POLICY, or the safe default if it has been set to
    something that would reopen GHSA-c6xg-fh3c-vvhh (e.g. empty, not a sandbox, or
    granting ``allow-same-origin``).
    """
    policy = getattr(settings, 'COURSE_ASSET_SANDBOX_POLICY', DEFAULT_ASSET_SANDBOX_POLICY)
    if _is_safe_sandbox_policy(policy):
        return policy
    _log_setting_error_once(
        "Unsafe COURSE_ASSET_SANDBOX_POLICY %r ignored; using the default sandbox policy instead.", policy
    )
    return DEFAULT_ASSET_SANDBOX_POLICY


def asset_sandbox_policy(content_type):
    """
    Return the Content-Security-Policy value to send for an asset of ``content_type``,
    or None if the type is exempt from sandboxing.

    An exemption only applies to inert types (see ``_is_exemptable_type``), so a
    mistaken COURSE_ASSET_SANDBOX_EXEMPT_TYPES entry such as ``text/html`` cannot
    switch the sandbox off for active content.
    """
    exempt = getattr(settings, 'COURSE_ASSET_SANDBOX_EXEMPT_TYPES', DEFAULT_ASSET_SANDBOX_EXEMPT_TYPES)
    normalized = (content_type or '').split(';', 1)[0].strip().lower()
    if normalized in exempt:
        if _is_exemptable_type(normalized):
            return None
        _log_setting_error_once(
            "COURSE_ASSET_SANDBOX_EXEMPT_TYPES lists %r, which can run script; sandboxing it anyway.", normalized
        )
    return configured_sandbox_policy()


def is_user_authorized(request, content, location):
    """
    Determines whether or not the user for this request is authorized to view the given asset.

    Any asset classes that have restrictions placed on them should also
    be marked as no-cache in `set_caching_headers`.
    """
    # Special-case python_lib.zip, since it often contains grading code that
    # shouldn't be revealed to learners.
    if location.path == course_code_library_asset_name():
        if has_studio_read_access(request.user, location.course_key) or \
           COURSE_CODE_LIBRARY_DOWNLOAD_ALLOWED.is_enabled(location.course_key):
            # Fall through to other access checks
            pass
        else:
            return False

    if not is_content_locked(content):
        return True

    if not hasattr(request, "user") or not request.user.is_authenticated:
        return False

    if not request.user.is_staff:
        deprecated = getattr(location, 'deprecated', False)
        if deprecated and not CourseEnrollment.is_enrolled_by_partial(request.user, location.course_key):
            return False
        if not deprecated and not CourseEnrollment.is_enrolled(request.user, location.course_key):
            return False

    return True


def load_asset_from_location(location):
    """
    Loads an asset based on its location, either retrieving it from a cache
    or loading it directly from the contentstore.
    """

    # See if we can load this item from cache.
    content = get_cached_content(location)
    if content is None:
        # Not in cache, so just try and load it from the asset manager.
        content = AssetManager.find(location, as_stream=True)

        # Now that we fetched it, let's go ahead and try to cache it. We cap this at 1MB
        # because it's the default for memcached and also we don't want to do too much
        # buffering in memory when we're serving an actual request.
        if content.length is not None and content.length < 1048576:
            content = content.copy_to_in_mem()
            set_cached_content(content)

    return content


def parse_range_header(header_value, content_length):
    """
    Returns the unit and a list of (start, end) tuples of ranges.

    Raises ValueError if header is syntactically invalid or does not contain a range.

    See spec for details: http://www.w3.org/Protocols/rfc2616/rfc2616-sec14.html#sec14.35
    """

    unit = None
    ranges = []

    if '=' in header_value:
        unit, byte_ranges_string = header_value.split('=')

        # Parse the byte ranges.
        for byte_range_string in byte_ranges_string.split(','):
            byte_range_string = byte_range_string.strip()
            # Case 0:
            if '-' not in byte_range_string:  # Invalid syntax of header value.  # lint-amnesty, pylint: disable=no-else-raise
                raise ValueError('Invalid syntax.')
            # Case 1: -500
            elif byte_range_string.startswith('-'):
                first = max(0, (content_length + int(byte_range_string)))
                last = content_length - 1
            # Case 2: 500-
            elif byte_range_string.endswith('-'):
                first = int(byte_range_string[0:-1])
                last = content_length - 1
            # Case 3: 500-999
            else:
                first, last = byte_range_string.split('-')
                first = int(first)
                last = min(int(last), content_length - 1)

            ranges.append((first, last))

    if len(ranges) == 0:
        raise ValueError('Invalid syntax')

    return unit, ranges
