#!/usr/bin/env python3
"""Log each namespace and track a relay announces under a prefix, one JSON line per message.

  discover.py URL --prefix NAMESPACE [--draft N] [-t SECONDS] [-k]

Sends SUBSCRIBE_NAMESPACE for the prefix and, from draft 18, SUBSCRIBE_TRACKS for it.
Lines: "ready" once both are answered; "namespace" for each NAMESPACE or PUBLISH_NAMESPACE;
"publish" for each PUBLISH, which it refuses (it wants no objects); "namespace-done" for each
withdrawal; "error" for a refused request; "end".
"""
import argparse
import asyncio
import json
import time


def emit(event, **fields):
    print(json.dumps({'event': event, **fields}), flush=True)


def joined(*parts):
    """Namespace fields (bytes or str, in tuples or alone) as one '/'-joined string."""
    out = []
    for part in parts:
        for field in part if isinstance(part, (tuple, list)) else [part]:
            if field:
                out.append(field.decode(errors='replace') if isinstance(field, bytes) else str(field))
    return '/'.join(out)


async def run(a):
    from aiomoqt.client import MOQTClient
    from aiomoqt.types import D16MessageType, MOQTMessageType, RequestErrorCode
    from aiomoqt.utils.url import parse_relay_url

    relay = parse_relay_url(a.url)
    client = MOQTClient(relay.host, relay.port, path=relay.path, use_quic=relay.use_quic,
                        verify_tls=not a.insecure, supported_drafts=a.draft)
    end = time.monotonic() + a.duration
    async with client.connect() as session:
        await session.client_session_init()

        async def on_publish_namespace(sess, msg):
            emit('namespace', namespace=joined(msg.namespace), via='PUBLISH_NAMESPACE')
            sess.publish_namespace_ok(msg)

        async def on_publish_namespace_done(sess, msg):
            emit('namespace-done', namespace=joined(msg.namespace), via='PUBLISH_NAMESPACE_DONE')

        async def on_namespace_done(sess, msg):
            emit('namespace-done', namespace=joined(a.prefix, getattr(msg, 'namespace_suffix', None)),
                 via='NAMESPACE_DONE')

        def on_publish(msg):
            emit('publish', namespace=joined(msg.track_namespace), track=joined(msg.track_name))
            session.subscribe_error(msg.request_id, error_code=RequestErrorCode.UNINTERESTED, reason='discovery only')

        session.register_handler(MOQTMessageType.PUBLISH_NAMESPACE, on_publish_namespace)
        # The default closes the session on a withdrawal.
        session.register_handler(MOQTMessageType.PUBLISH_NAMESPACE_DONE, on_publish_namespace_done)
        session.register_handler(D16MessageType.NAMESPACE_DONE, on_namespace_done)
        session.register_publish_route(a.prefix, on_publish)
        requests = [('SUBSCRIBE_NAMESPACE', lambda: session.subscribe_namespace(
            a.prefix, subscribe_options=2, wait_response=True))]
        if session.negotiated_draft >= 18:
            requests.append(('SUBSCRIBE_TRACKS', lambda: session.subscribe_tracks(a.prefix, wait_response=True)))
        for name, request in requests:
            try:
                await request()
            except Exception as exc:
                emit('error', request=name, detail=str(exc))
        emit('ready', draft=int(session.negotiated_draft))
        while (left := end - time.monotonic()) > 0:
            try:
                msg = await session.await_namespace(timeout=left)
            except (asyncio.TimeoutError, TimeoutError):
                break
            emit('namespace', namespace=joined(a.prefix, msg.namespace_suffix), via='NAMESPACE')
    emit('end')


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('url')
    p.add_argument('--prefix', required=True)
    p.add_argument('--draft', type=int, default=None)
    p.add_argument('-t', '--duration', type=float, default=10)
    p.add_argument('-k', '--insecure', action='store_true')
    asyncio.run(run(p.parse_args()))


if __name__ == '__main__':
    main()
