"""Extra routes for parked product work.

clipdrop calls dispatch() after the request gate. Return True only after
the handler has sent a response. Return False to leave the request on the
existing routes.
"""


def dispatch(handler, path, method):
    return False
