"""API error responses people can read, and server faults that never leak internals."""

import logging
import uuid

from django.http import JsonResponse
from rest_framework.views import exception_handler as drf_exception_handler
from rest_framework.views import set_rollback

logger = logging.getLogger('bulkmailer.errors')

SERVER_FAULT = 'Something went wrong on our side. Please try again in a moment.'


def new_reference():
    return uuid.uuid4().hex[:10].upper()


def api_exception_handler(exc, context):
    """DRF errors keep their shape; anything unexpected becomes a JSON 500 with a reference."""
    response = drf_exception_handler(exc, context)
    if response is not None:
        return response
    reference = new_reference()
    view = context.get('view')
    request = context.get('request')
    logger.exception('Unhandled API error %s in %s %s', reference,
                     type(view).__name__ if view else '-', getattr(request, 'path', '-'))
    set_rollback()
    response = JsonResponse({'detail': SERVER_FAULT, 'reference': reference}, status=500)
    response['Cache-Control'] = 'no-store'
    return response


def _wants_json(request):
    return request.path.startswith('/api/')


def server_error(request, *args, **kwargs):
    """Django-level 500 (outside DRF views). Django has already logged the traceback."""
    if _wants_json(request):
        return JsonResponse({'detail': SERVER_FAULT, 'reference': new_reference()}, status=500)
    from django.views.defaults import server_error as html_server_error
    return html_server_error(request, *args, **kwargs)


def not_found(request, exception=None, *args, **kwargs):
    if _wants_json(request):
        return JsonResponse({'detail': 'Not found.'}, status=404)
    from django.views.defaults import page_not_found
    return page_not_found(request, exception, *args, **kwargs)
